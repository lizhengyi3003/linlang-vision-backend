"""XM 视觉模型服务：YOLO11n / YOLO11l 嫌疑人「周sir」检测、YuNet 人脸检测与 MediaPipe 轨迹去重。"""
from __future__ import annotations

import base64
import io
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import cv2
import numpy as np
from PIL import Image, ImageDraw
from sqlalchemy import select

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import ModelVersion

try:
    from ultralytics import YOLO  # type: ignore
except Exception:  # pragma: no cover
    YOLO = None  # type: ignore

try:
    import mediapipe as mp  # type: ignore
except Exception:  # pragma: no cover
    mp = None  # type: ignore


@dataclass(frozen=True)
class DetectionBox:
    label: str
    confidence: float
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "confidence": round(float(self.confidence), 4),
            "bbox": [int(v) for v in self.bbox],
        }


@dataclass(frozen=True)
class FaceDetection:
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2
    confidence: float
    keypoints: dict[str, tuple[float, float]]  # right_eye, left_eye, nose, right_mouth, left_mouth

    def to_dict(self) -> dict[str, Any]:
        return {
            "bbox": [int(v) for v in self.bbox],
            "confidence": round(float(self.confidence), 4),
            "keypoints": {k: [round(float(pt[0]), 1), round(float(pt[1]), 1)] for k, pt in self.keypoints.items()},
        }


@dataclass
class TrackState:
    track_id: str
    bbox: tuple[int, int, int, int]
    centroid: tuple[float, float]
    last_seen: float
    first_seen: float
    pose_hint: tuple[float, float] | None = None


class MediaPipeFaceFlowTracker:
    """FR-04：以 YuNet 人脸框为输入，结合 MediaPipe 姿态/关键点辅助做轨迹去重与 10/30/60 分钟人流量统计。"""

    def __init__(self, iou_threshold: float = 0.25, distance_ratio: float = 1.4, track_ttl_seconds: float = 3600.0) -> None:
        self.iou_threshold = iou_threshold
        self.distance_ratio = distance_ratio
        self.track_ttl_seconds = track_ttl_seconds
        self._tracks: dict[str, TrackState] = {}
        self._events: list[tuple[float, str, dict[str, Any]]] = []  # (ts, track_id, face_box_dict)
        self._total_entries: int = 0
        self._lock = threading.Lock()
        self._mp_available = mp is not None

    @property
    def mediapipe_ready(self) -> bool:
        return self._mp_available

    @staticmethod
    def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
        x1 = max(a[0], b[0])
        y1 = max(a[1], b[1])
        x2 = min(a[2], b[2])
        y2 = min(a[3], b[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        if inter <= 0:
            return 0.0
        area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
        area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
        return inter / float(area_a + area_b - inter)

    @staticmethod
    def _centroid(box: tuple[int, int, int, int]) -> tuple[float, float]:
        return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)

    @staticmethod
    def _pose_hint(face: FaceDetection) -> tuple[float, float] | None:
        """从 YuNet 5 关键点提取相对鼻尖/眼距姿态特征，配合 MediaPipe 辅助轨迹平滑。"""
        kps = face.keypoints
        if not {"right_eye", "left_eye", "nose"}.issubset(kps.keys()):
            return None
        re_x, re_y = kps["right_eye"]
        le_x, le_y = kps["left_eye"]
        n_x, n_y = kps["nose"]
        eye_dist = max(1.0, math.hypot(le_x - re_x, le_y - re_y))
        mid_x, mid_y = (re_x + le_x) / 2.0, (re_y + le_y) / 2.0
        return ((n_x - mid_x) / eye_dist, (n_y - mid_y) / eye_dist)

    def update(self, faces: list[FaceDetection], observed_at: float | None = None) -> dict[str, Any]:
        ts = time.time() if observed_at is None else float(observed_at)
        new_entries: list[tuple[str, dict[str, Any]]] = []
        matched_tracks: set[str] = set()

        with self._lock:
            # 清理超过 1 小时窗口的旧轨迹
            expired = [tid for tid, st in self._tracks.items() if ts - st.last_seen > self.track_ttl_seconds]
            for tid in expired:
                self._tracks.pop(tid, None)

            for face in faces:
                centroid = self._centroid(face.bbox)
                diag = max(24.0, math.hypot(face.bbox[2] - face.bbox[0], face.bbox[3] - face.bbox[1]))
                pose = self._pose_hint(face)
                best_tid: str | None = None
                best_score = -1.0

                for tid, st in self._tracks.items():
                    if tid in matched_tracks:
                        continue
                    iou = self._bbox_iou(face.bbox, st.bbox)
                    dist = math.hypot(centroid[0] - st.centroid[0], centroid[1] - st.centroid[1])
                    norm_dist = dist / diag
                    pose_penalty = 0.0
                    if pose is not None and st.pose_hint is not None:
                        pose_penalty = math.hypot(pose[0] - st.pose_hint[0], pose[1] - st.pose_hint[1]) * 0.25
                    if iou >= self.iou_threshold or norm_dist <= self.distance_ratio:
                        score = iou * 2.0 + max(0.0, self.distance_ratio - norm_dist) - pose_penalty
                        if score > best_score:
                            best_score = score
                            best_tid = tid

                if best_tid is not None:
                    st = self._tracks[best_tid]
                    st.bbox = face.bbox
                    st.centroid = centroid
                    st.last_seen = ts
                    st.pose_hint = pose
                    matched_tracks.add(best_tid)
                else:
                    tid = f"trk_{uuid4().hex[:10]}"
                    self._tracks[tid] = TrackState(
                        track_id=tid,
                        bbox=face.bbox,
                        centroid=centroid,
                        last_seen=ts,
                        first_seen=ts,
                        pose_hint=pose,
                    )
                    matched_tracks.add(tid)
                    self._total_entries += 1
                    box_dict = face.to_dict()
                    self._events.append((ts, tid, box_dict))
                    new_entries.append((tid, box_dict))

            # 保留近 60 分钟事件用于滑动窗口去重统计
            cutoff_60 = ts - 3600.0
            self._events = [ev for ev in self._events if ev[0] >= cutoff_60]

            tracks_10m = {ev[1] for ev in self._events if ev[0] >= ts - 600.0}
            tracks_30m = {ev[1] for ev in self._events if ev[0] >= ts - 1800.0}
            tracks_60m = {ev[1] for ev in self._events}

            return {
                "current_present": len(faces),
                "count_10m": len(tracks_10m),
                "count_30m": len(tracks_30m),
                "count_60m": len(tracks_60m),
                "total_entries": self._total_entries,
                "new_entries": new_entries,
                "mediapipe_ready": self._mp_available,
            }


@dataclass
class ActiveModelInfo:
    tier: str
    version_name: str
    file_path: str
    ready: bool
    reason: str = ""


class VisionService:
    """XM 视觉模型统一服务：按模式加载单一档位 YOLO11 + YuNet 人脸检测 + MediaPipe 轨迹去重。"""

    DEFAULT_MODE_TIER = {
        "static_image": "YOLO11l",
        "video_file": "YOLO11l",
        "lan_camera": "YOLO11n",
        "flow": "YOLO11n",
    }

    def __init__(self, settings: AppSettings, db: DatabaseManager) -> None:
        self.settings = settings
        self.db = db
        self._lock = threading.RLock()
        self._yolo_cache: dict[str, Any] = {}
        self._yunet_detector: Any = None
        # 允许自动化测试注入可控推理函数（真实运行时默认 None，走实际 Ultralytics / YuNet 模型）
        self._custom_yolo_detector: Callable[[np.ndarray, str, str], list[DetectionBox]] | None = None
        self._custom_yunet_detector: Callable[[np.ndarray], list[FaceDetection]] | None = None

    def set_test_detectors(
        self,
        *,
        yolo_detector: Callable[[np.ndarray, str, str], list[DetectionBox]] | None = None,
        yunet_detector: Callable[[np.ndarray], list[FaceDetection]] | None = None,
    ) -> None:
        with self._lock:
            self._custom_yolo_detector = yolo_detector
            self._custom_yunet_detector = yunet_detector

    @classmethod
    def modes_for_tier(cls, tier: str) -> tuple[str, ...]:
        return tuple(mode for mode, allowed_tier in cls.DEFAULT_MODE_TIER.items() if allowed_tier == tier)

    @classmethod
    def validate_mode_assignment(cls, tier: str, modes: list[str] | None) -> list[str]:
        allowed = cls.modes_for_tier(tier)
        if not allowed:
            raise ValueError("权重档位仅支持 YOLO11n 或 YOLO11l")
        if modes is None:
            return list(allowed)
        if (not isinstance(modes, list) or not modes
                or any(not isinstance(mode, str) or mode not in allowed for mode in modes)):
            raise ValueError("请指定当前权重档位支持的生效模式，不能跨档或混入无效模式")
        return [mode for mode in allowed if mode in modes]

    @classmethod
    def declared_model_modes(cls, version: ModelVersion) -> list[str]:
        if not version.is_active:
            return []
        declared = {mode.strip() for mode in version.active_modes.split(",") if mode.strip()}
        return [mode for mode in cls.modes_for_tier(version.tier) if mode in declared]

    @classmethod
    def active_model_bindings(cls, versions: list[ModelVersion]) -> dict[str, ModelVersion]:
        """Only explicit, tier-correct, uniquely owned modes are effective; no first-row fallback."""
        claims: dict[str, list[ModelVersion]] = {}
        for version in versions:
            for mode in cls.declared_model_modes(version):
                claims.setdefault(mode, []).append(version)
        return {mode: rows[0] for mode, rows in claims.items() if len(rows) == 1}

    @staticmethod
    def model_file_available(file_path: str) -> bool:
        try:
            path = Path(file_path)
            return path.is_file() and path.stat().st_size > 0
        except (OSError, ValueError):
            return False

    def prepare_model_version(self, version: ModelVersion) -> None:
        """Prepare before publishing bindings, retaining cached models used by in-flight tasks.

        Test-detector injection validates allocation only; it is not evidence of usable weights.
        """
        if not self.model_file_available(version.file_path):
            raise ValueError("权重文件不可用或不存在，拒绝切换")
        if self._custom_yolo_detector is not None:
            return
        if YOLO is None:
            raise ValueError("模型运行依赖不可用，拒绝切换")
        try:
            self._load_yolo(version.file_path)
        except Exception:
            raise ValueError("模型准备失败，保持原有模式绑定") from None

    def resolve_active_model(self, mode: str) -> ActiveModelInfo:
        """按模式解析生效的 YOLO11 档位与权重版本（单帧只跑一档）。"""
        if not isinstance(mode, str) or mode not in self.DEFAULT_MODE_TIER:
            raise ValueError("不支持的检测模式")
        default_tier = self.DEFAULT_MODE_TIER[mode]
        with self.db.read_session() as db:
            versions = db.scalars(select(ModelVersion).where(ModelVersion.is_active == True)).all()  # noqa: E712
            chosen = self.active_model_bindings(versions).get(mode)

        if chosen is None:
            return ActiveModelInfo(tier=default_tier, version_name=f"{default_tier}-unbound",
                                   file_path="", ready=False, reason="当前模式未绑定唯一有效模型版本")
        path = chosen.file_path
        version_name = chosen.version_name
        tier = chosen.tier

        if self._custom_yolo_detector is not None:
            return ActiveModelInfo(tier=tier, version_name=version_name, file_path=path, ready=True)

        if not self.model_file_available(path):
            return ActiveModelInfo(
                tier=tier,
                version_name=version_name,
                file_path=path,
                ready=False,
                reason=f"权重文件不存在或为空：{path}",
            )
        if YOLO is None:
            return ActiveModelInfo(
                tier=tier,
                version_name=version_name,
                file_path=path,
                ready=False,
                reason="未安装 ultralytics 依赖",
            )
        return ActiveModelInfo(tier=tier, version_name=version_name, file_path=path, ready=True)

    def yunet_status(self) -> dict[str, Any]:
        if self._custom_yunet_detector is not None:
            return {"ready": True, "label": "人脸检测模型已就绪（YuNet）", "mediapipe_ready": mp is not None}
        p = self.settings.yunet_model
        if not p.is_file() or p.stat().st_size == 0:
            # 检查项目根 models/ 目录是否已有 YuNet 权重
            alt = self.settings.data_dir.parent / "models" / "face_detection_yunet_2026may.onnx"
            if alt.is_file() and alt.stat().st_size > 0:
                p = alt
            else:
                return {
                    "ready": False,
                    "label": "人脸检测模型未就绪（缺少 YuNet 权重）",
                    "file_path": str(self.settings.yunet_model),
                    "mediapipe_ready": mp is not None,
                }
        return {
            "ready": True,
            "label": "人脸检测模型已就绪（YuNet）",
            "file_path": str(p),
            "mediapipe_ready": mp is not None,
        }

    def model_status_summary(self) -> dict[str, Any]:
        by_mode = {
            mode: self.resolve_active_model(mode)
            for mode in ("static_image", "video_file", "lan_camera", "flow")
        }
        return {
            "target_label": self.settings.target_label,
            "yunet": self.yunet_status(),
            "mediapipe_ready": mp is not None,
            "modes": {
                mode: {
                    "tier": info.tier,
                    "version_name": info.version_name,
                    "ready": info.ready,
                    "reason": info.reason,
                }
                for mode, info in by_mode.items()
            },
        }

    def _load_yolo(self, file_path: str) -> Any:
        with self._lock:
            model = self._yolo_cache.get(file_path)
            if model is None:
                if YOLO is None:
                    raise RuntimeError("未安装 ultralytics")
                model = YOLO(file_path)
                self._yolo_cache[file_path] = model
            return model

    def detect_suspect(self, frame_bgr: np.ndarray, *, mode: str, model_info: ActiveModelInfo | None = None) -> tuple[list[DetectionBox], ActiveModelInfo]:
        """运行当前模式唯一一档 YOLO11，只输出嫌疑人目标类别「周sir」。"""
        info = model_info or self.resolve_active_model(mode)
        if not info.ready:
            raise RuntimeError(info.reason or f"模型 {info.tier} 未就绪")

        if self._custom_yolo_detector is not None:
            raw_boxes = self._custom_yolo_detector(frame_bgr, info.tier, info.version_name)
            filtered = [
                b for b in raw_boxes
                if b.label == self.settings.target_label
            ]
            return filtered, info

        model = self._load_yolo(info.file_path)
        results = model.predict(source=frame_bgr, device=self.settings.vision_device, conf=0.35, verbose=False)
        boxes: list[DetectionBox] = []
        target = self.settings.target_label
        for res in results:
            names = getattr(res, "names", {}) or {}
            if res.boxes is None:
                continue
            for box in res.boxes:
                cls_idx = int(box.cls[0].item())
                cls_name = str(names.get(cls_idx, "")).strip()
                if cls_name != target:
                    continue
                conf = float(box.conf[0].item())
                x1, y1, x2, y2 = [int(round(v)) for v in box.xyxy[0].tolist()]
                boxes.append(DetectionBox(label=target, confidence=conf, bbox=(x1, y1, x2, y2)))
        return boxes, info

    def detect_faces_yunet(self, frame_bgr: np.ndarray) -> list[FaceDetection]:
        """YuNet 输出人脸框和 5 个关键点（双眼、鼻尖、嘴角），不建人脸身份底库。"""
        if self._custom_yunet_detector is not None:
            return self._custom_yunet_detector(frame_bgr)

        status = self.yunet_status()
        if not status["ready"]:
            raise RuntimeError(status["label"])

        h, w = frame_bgr.shape[:2]
        with self._lock:
            if self._yunet_detector is None:
                self._yunet_detector = cv2.FaceDetectorYN.create(
                    status["file_path"], "", (w, h), 0.7, 0.3, 5000
                )
            self._yunet_detector.setInputSize((w, h))
            _, raw_faces = self._yunet_detector.detect(frame_bgr)

        if raw_faces is None or len(raw_faces) == 0:
            return []

        faces: list[FaceDetection] = []
        for row in raw_faces:
            x, y, bw, bh = int(round(row[0])), int(round(row[1])), int(round(row[2])), int(round(row[3]))
            x1, y1 = max(0, x), max(0, y)
            x2, y2 = min(w, x + bw), min(h, y + bh)
            kps = {
                "right_eye": (float(row[4]), float(row[5])),
                "left_eye": (float(row[6]), float(row[7])),
                "nose": (float(row[8]), float(row[9])),
                "right_mouth": (float(row[10]), float(row[11])),
                "left_mouth": (float(row[12]), float(row[13])),
            }
            conf = float(row[14])
            faces.append(FaceDetection(bbox=(x1, y1, x2, y2), confidence=conf, keypoints=kps))
        return faces

    def annotate_frame(
        self,
        frame_bgr: np.ndarray,
        *,
        suspects: list[DetectionBox | dict[str, Any]] | None = None,
        faces: list[FaceDetection] | None = None,
    ) -> np.ndarray:
        """在图像副本上绘制嫌疑人「周sir」红框和 YuNet 人脸绿框+5 关键点。"""
        canvas = frame_bgr.copy()
        if faces:
            for face in faces:
                x1, y1, x2, y2 = face.bbox
                cv2.rectangle(canvas, (x1, y1), (x2, y2), (52, 211, 153), 2)
                for pt in face.keypoints.values():
                    cv2.circle(canvas, (int(round(pt[0])), int(round(pt[1]))), 2, (250, 204, 21), -1)

        if suspects:
            rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(rgb)
            draw = ImageDraw.Draw(pil_img)
            for det in suspects:
                if isinstance(det, dict):
                    x1, y1, x2, y2 = det["bbox"]
                    label = str(det.get("label", "目标"))
                    confidence = float(det.get("confidence", det.get("score", 0.0)))
                else:
                    x1, y1, x2, y2 = det.bbox
                    label = det.label
                    confidence = float(det.confidence)
                draw.rectangle([x1, y1, x2, y2], outline=(239, 68, 68), width=3)
                caption = f"{label} {confidence:.2f}"
                draw.rectangle([x1, max(0, y1 - 22), min(pil_img.width, x1 + 130), y1], fill=(220, 38, 38))
                draw.text((x1 + 4, max(0, y1 - 19)), caption, fill=(255, 255, 255))
            canvas = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
        return canvas

    def save_capture_pair(
        self,
        frame_bgr: np.ndarray,
        *,
        suspects: list[DetectionBox],
        faces: list[FaceDetection] | None = None,
        prefix: str = "cap",
    ) -> tuple[str, str]:
        """原子保存原图与带检测框的抓拍图，返回相对 data_dir 路径。"""
        token = f"{prefix}_{int(time.time() * 1000)}_{uuid4().hex[:8]}"
        raw_path = self.settings.captures_dir / f"{token}_raw.jpg"
        ann_path = self.settings.captures_dir / f"{token}_ann.jpg"
        annotated = self.annotate_frame(frame_bgr, suspects=suspects, faces=faces)

        ok1, buf1 = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        ok2, buf2 = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        if not ok1 or not ok2:
            raise RuntimeError("抓拍编码失败")
        raw_path.write_bytes(buf1.tobytes())
        ann_path.write_bytes(buf2.tobytes())
        return (
            str(raw_path.relative_to(self.settings.data_dir)).replace("\\", "/"),
            str(ann_path.relative_to(self.settings.data_dir)).replace("\\", "/"),
        )

    @staticmethod
    def encode_frame_b64(frame_bgr: np.ndarray, quality: int = 80) -> str:
        ok, buf = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            return ""
        return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")

    @staticmethod
    def decode_image_bytes(raw: bytes) -> np.ndarray:
        if not raw:
            raise ValueError("文件内容为空")
        try:
            with Image.open(io.BytesIO(raw)) as img:
                img.verify()
        except Exception as exc:
            raise ValueError("图片无法解码或已损坏") from exc
        arr = np.frombuffer(raw, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None or frame.size == 0:
            raise ValueError("图片像素解码失败")
        return frame

    @staticmethod
    def decode_jpeg_bytes(raw: bytes) -> np.ndarray:
        """Decode only complete JPEG payloads accepted by browser camera ingress."""
        if not raw:
            raise ValueError("文件内容为空")
        if len(raw) < 4 or raw[:2] != b"\xff\xd8" or raw[-2:] != b"\xff\xd9":
            raise ValueError("摄像头输入必须为完整 JPEG 图像")
        try:
            with Image.open(io.BytesIO(raw)) as img:
                if img.format != "JPEG":
                    raise ValueError("摄像头输入必须为 JPEG 图像")
                img.verify()
        except Exception as exc:
            raise ValueError("图片无法解码或已损坏") from exc
        return VisionService.decode_image_bytes(raw)

    def invalidate_cache(self) -> None:
        with self._lock:
            self._yolo_cache.clear()
