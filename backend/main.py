from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import accounts, agent, archive, monitor, personnel
from .runtime import Runtime
from .gateway import RequestBudgetMiddleware
from .security import valid_origin
from .settings import DIST, ORIGINS


@asynccontextmanager
async def lifespan(app: FastAPI):
    runtime = Runtime()
    app.state.runtime = runtime
    await runtime.start()
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="临澜港视觉分析", lifespan=lifespan, docs_url=None,
              redoc_url=None, openapi_url=None)
app.add_middleware(RequestBudgetMiddleware)


@app.middleware("http")
async def protect_requests(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not valid_origin(request.headers.get("origin")):
        return JSONResponse({"detail": "请求来源无效"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' blob: data:; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' " + " ".join(sorted(
            origin.replace("https://", "wss://").replace("http://", "ws://")
            for origin in ORIGINS
        )) + "; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    if request.url.path == "/api" or request.url.path.startswith(("/api/", "/_internal/")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/_internal/health", include_in_schema=False)
def health(request: Request):
    # This path is only available behind the private origin Access app. The
    # public Worker never forwards /_internal from a visitor.
    runtime = request.app.state.runtime
    return {"api": "ready", "release": os.getenv("APP_RELEASE_SHA"),
            "models": {"face": runtime.vision_state,
            "object": runtime.object_state}, "camera": runtime.camera_state}


for router in (accounts.router, archive.router, monitor.router, agent.router, personnel.router):
    app.include_router(router)


if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/", include_in_schema=False)
def home():
    index = DIST / "index.html"
    if not index.is_file():
        raise HTTPException(503, "请先运行 npm ci 和 npm run build 构建前端")
    return FileResponse(index)
