import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def project_path(variable: str, default: str) -> Path:
    return (ROOT / os.getenv(variable, default)).resolve()


DATA = project_path("APP_DATA_DIR", ".app-data")
MODELS = project_path("APP_MODEL_DIR", "models")
DIST = ROOT / "frontend" / "dist"
DEVICE = os.getenv("VISION_DEVICE", "0")
THRESHOLD = float(os.getenv("FACE_THRESHOLD", "0.363"))
MARGIN = 0.05
OBJECT_THRESHOLD = float(os.getenv("OBJECT_THRESHOLD", "0.82"))
OBJECT_MARGIN = 0.035
PHOTO_LIMIT = int(os.getenv("SUBJECT_PHOTO_LIMIT", "500"))
BATCH_LIMIT = 5
PUBLIC_MODE = os.getenv("APP_PUBLIC_MODE", "0") == "1"
DetectionMode = Literal["face", "object"]
MAX_IMAGE = 10 * 1024 * 1024
MAX_FRAME = 384 * 1024
DAY = 86400
CAMERA = "laptop"
ORIGINS = frozenset(
    item.strip() for item in os.getenv(
        "APP_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
    ).split(",")
)
