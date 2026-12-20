"""项目配置模块：读取 .env 与运行目录约定。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

DEFAULT_SYSTEM_PROMPT = (
    "你是海关缉私智能研判辅助助手，专注协助关员围绕缉私估查、嫌疑人筛查画面与业务合规规则"
    "提供结构化辅助分析。你的回答仅作为画面和提问的辅助说明，不构成对在场人员或组织的最终认定，"
    "所有业务结论必须结合系统数据并由在场关员人工核验确认。"
)

MANDATORY_DISCLAIMER = (
    "【人工核验提示】以上分析仅是对画面与提问的辅助说明，不构成对在场人员或组织的认定，"
    "实际业务请结合系统数据与在场关员人工核验。"
)


def _resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (ROOT_DIR / p).resolve()


def _origin(raw: str) -> str:
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError("APP_ORIGINS must contain origin URLs without a path")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _origins(raw: str) -> tuple[str, ...]:
    values = tuple(_origin(item) for item in raw.split(",") if item.strip())
    return tuple(dict.fromkeys(values))


def _ws_base(raw: str) -> str | None:
    value = raw.strip().rstrip("/")
    if not value:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme not in {"ws", "wss"} or not parsed.netloc or parsed.path
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError("WS_PUBLIC_BASE must be a ws:// or wss:// URL without query or fragment")
    return value


def _bool_env(raw: str, name: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{name} must be a boolean environment value")


@dataclass
class AppSettings:
    host: str
    port: int
    ws_port: int
    ws_token_query_enabled: bool
    public_mode: bool
    data_dir: Path
    db_path: Path
    uploads_dir: Path
    captures_dir: Path
    exports_dir: Path
    weights_dir: Path
    workspace_dir: Path
    templates_dir: Path
    static_dir: Path
    app_origins: tuple[str, ...]
    ws_public_base: str | None
    session_cookie_secure: bool
    secret_key: str
    default_admin_username: str
    default_admin_password: str
    target_label: str
    yolo11n_weights: Path
    yolo11l_weights: Path
    yunet_model: Path
    vision_device: str
    max_static_images: int = 20
    max_static_image_bytes: int = 20 * 1024 * 1024
    max_video_bytes: int = 200 * 1024 * 1024
    max_chat_image_bytes: int = 10 * 1024 * 1024
    session_ttl_seconds: int = 7 * 86400
    workbench_version: str = "v1.1.0"
    admin_version: str = "v1.1.0"

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.uploads_dir,
            self.captures_dir,
            self.exports_dir,
            self.weights_dir,
            self.workspace_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def load_settings(data_dir_override: str | Path | None = None) -> AppSettings:
    data_dir = (
        Path(data_dir_override).resolve()
        if data_dir_override is not None
        else _resolve_path(os.getenv("APP_STORAGE_DIR", "data"))
    )
    db_override = os.getenv("APP_DB_PATH")
    db_path = _resolve_path(db_override) if db_override and data_dir_override is None else (data_dir / "app.sqlite3")
    uploads_dir = data_dir / "uploads"
    captures_dir = data_dir / "captures"
    exports_dir = data_dir / "exports"
    weights_dir = data_dir / "weights"
    workspace_dir = _resolve_path(os.getenv("APP_WORKSPACE_DIR", "workspace"))

    yolo11n_default = str(weights_dir / "yolo11n.pt")
    yolo11l_default = str(weights_dir / "yolo11l.pt")
    yunet_default = str(weights_dir / "face_detection_yunet_2026may.onnx")

    settings = AppSettings(
        host=os.getenv("APP_HOST", "0.0.0.0"),
        port=int(os.getenv("APP_PORT", "8000")),
        ws_port=int(os.getenv("WS_PORT", "8001")),
        ws_token_query_enabled=_bool_env(os.getenv("WS_TOKEN_QUERY_ENABLED", "1"), "WS_TOKEN_QUERY_ENABLED"),
        public_mode=_bool_env(os.getenv("APP_PUBLIC_MODE", "0"), "APP_PUBLIC_MODE"),
        data_dir=data_dir,
        db_path=db_path,
        uploads_dir=uploads_dir,
        captures_dir=captures_dir,
        exports_dir=exports_dir,
        weights_dir=weights_dir,
        workspace_dir=workspace_dir,
        templates_dir=ROOT_DIR / "app" / "templates",
        static_dir=ROOT_DIR / "app" / "static",
        app_origins=_origins(os.getenv("APP_ORIGINS", "")),
        ws_public_base=_ws_base(os.getenv("WS_PUBLIC_BASE", "")),
        session_cookie_secure=_bool_env(os.getenv("SESSION_COOKIE_SECURE", "0"), "SESSION_COOKIE_SECURE"),
        secret_key=os.getenv("APP_SECRET_KEY", ""),
        default_admin_username=os.getenv("DEFAULT_ADMIN_USERNAME", "admin"),
        default_admin_password=os.getenv("DEFAULT_ADMIN_PASSWORD", "admin123456"),
        target_label=os.getenv("TARGET_LABEL", "周sir"),
        yolo11n_weights=_resolve_path(os.getenv("YOLO11N_WEIGHTS", yolo11n_default)),
        yolo11l_weights=_resolve_path(os.getenv("YOLO11L_WEIGHTS", yolo11l_default)),
        yunet_model=_resolve_path(os.getenv("YUNET_MODEL", yunet_default)),
        vision_device=os.getenv("VISION_DEVICE", "cpu"),
    )
    if settings.ws_public_base:
        public_scheme = "https" if settings.ws_public_base.startswith("wss:") else "http"
        ws_origin = public_scheme + "://" + urlsplit(settings.ws_public_base).netloc.lower()
        if settings.app_origins and ws_origin not in settings.app_origins:
            raise ValueError("WS_PUBLIC_BASE must match one configured APP_ORIGINS entry")
    if settings.public_mode:
        for name in ("APP_STORAGE_DIR", "APP_WORKSPACE_DIR"):
            if not os.getenv(name) or not Path(os.environ[name]).is_absolute():
                raise ValueError("public mode requires explicit absolute private storage and workspace paths")
        password = settings.default_admin_password
        if len(password) < 24 or password == "admin123456" or not settings.secret_key.strip():
            raise ValueError("public mode requires a private strong admin password and APP_SECRET_KEY")
        if (not settings.session_cookie_secure or settings.ws_token_query_enabled
                or not settings.app_origins or any(not x.startswith("https://") for x in settings.app_origins)
                or not settings.ws_public_base or not settings.ws_public_base.startswith("wss://")):
            raise ValueError("public mode requires explicit HTTPS origins, same-origin WSS and Secure cookies without query tokens")
    settings.ensure_dirs()
    return settings
