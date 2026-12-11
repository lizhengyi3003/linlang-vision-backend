"""FR-08 数智指挥大屏指标聚合控制器（工作台与管理端共用同一套指标）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.controllers.deps import get_container, require_user
from app.services.security_service import AuthUser

router = APIRouter(prefix="/api/screen")


@router.get("/metrics")
def screen_metrics(request: Request, _actor: AuthUser = Depends(require_user)):
    return get_container(request).metrics.build_metrics()
