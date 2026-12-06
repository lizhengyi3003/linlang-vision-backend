import io
import math
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from .settings import DEVICE, MARGIN, MODELS, THRESHOLD

REASONS = {
    "no_face": "未检测到人脸",
    "too_small": "人脸面积过小",
    "lighting": "光线过暗或过亮",
    "blur": "人脸不够清晰",
    "landmarks": "无法定位人脸关键点",
    "pose": "请使用正脸照片",
    "multiple_faces": "登记照需要只包含一张人脸",
    "below_threshold": "相似度不足",
    "ambiguous": "候选相似度接近",
    "empty_gallery": "尚无可用模板",
    "candidate": "待人工复核",
}


class InvalidImage(ValueError):
    pass


def decode(content: bytes, *, frame: bool = False) -> np.ndarray:
    try:
        with Image.open(io.BytesIO(content)) as image:
            allowed = {"JPEG"} if frame else {"JPEG", "PNG"}
            max_side = 1920 if frame else 4096
            if (image.format not in allowed or getattr(image, "n_frames", 1) != 1
                    or max(image.size) > max_side or min(image.size) < 64):
                raise InvalidImage("请使用规定尺寸的单帧 JPEG 或 PNG 图片")
            rgb = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise InvalidImage("无法读取图片") from exc


def jpeg(image: np.ndarray) -> bytes:
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 88])
    if not ok:
        raise InvalidImage("无法编码图片")
    return encoded.tobytes()


@dataclass
class Face:
    box: tuple[int, int, int, int]
    reason: str | None = None
    vector: np.ndarray | None = None
    detector_label: str | None = None


@dataclass
class GalleryEntry:
    id: str
    code: str
    label: str
    revision: int
    vectors: np.ndarray


def scores(vector: np.ndarray, gallery: list[GalleryEntry]) -> list[tuple[float, GalleryEntry]]:
    ranked = []
    for entry in gallery:
        similarities = np.einsum("ij,j->i", entry.vectors, vector)
        ranked.append((float(np.clip(np.max(similarities), -1, 1)), entry))
    return sorted(ranked, key=lambda item: (-item[0], item[1].id))


def match(face: Face, gallery: list[GalleryEntry], threshold: float = THRESHOLD, margin: float = MARGIN) -> dict:
    reason = face.reason
    result: dict = {"box": list(face.box)}
    if face.detector_label:
        result["detector_label"] = face.detector_label
    if reason is None and face.vector is not None:
        ranked = scores(face.vector, gallery)
        if not ranked:
            reason = "empty_gallery"
        else:
            best, entry = ranked[0]
            result["score"] = round(best, 4)
            if best < threshold:
                reason = "below_threshold"
            elif len(ranked) > 1 and best - ranked[1][0] < margin:
                reason = "ambiguous"
            else:
                reason = "candidate"
                result.update(subject_id=entry.id, code=entry.code, label=entry.label,
                              revision=entry.revision)
    return {**result, "status": reason, "message": REASONS.get(reason, "")}


def results(faces: list[Face], gallery: list[GalleryEntry], threshold: float) -> list[dict]:
    return [match(face, gallery, threshold) for face in faces] if faces else [
        {"status": "no_face", "message": REASONS["no_face"]}
    ]


class Vision:
    def __init__(self):
        from ultralytics import YOLO

        cv2.setNumThreads(2)
        self.detector = YOLO(MODELS / "yolov11n-face.pt", task="detect")
        self.landmarks = cv2.FaceDetectorYN.create(
            str(MODELS / "face_detection_yunet_2026may.onnx"), "", (160, 160), 0.68, 0.3, 32
        )
        self.embedder = cv2.FaceRecognizerSF.create(
            str(MODELS / "face_recognition_sface_2021dec.onnx"), ""
        )
        self.detect(np.zeros((480, 640, 3), dtype=np.uint8))
        # Exercise both ONNX networks during startup, even when there is no face.
        self.landmarks.detect(np.zeros((160, 160, 3), dtype=np.uint8))
        self.embedder.feature(np.zeros((112, 112, 3), dtype=np.uint8))

    def detect(self, image: np.ndarray) -> list[tuple[int, int, int, int]]:
        prediction = self.detector.predict(
            image, imgsz=640, conf=0.35, max_det=12, verbose=False, device=DEVICE
        )[0]
        return [tuple(int(value) for value in box) for box in prediction.boxes.xyxy.cpu().tolist()]

    def process(self, image: np.ndarray, *, enrollment: bool = False) -> list[Face]:
        boxes = self.detect(image)
        if enrollment and len(boxes) > 1:
            return [Face(boxes[0], "multiple_faces")]
        return [self.extract(image, box, enrollment) for box in boxes]

    def extract(self, image: np.ndarray, box: tuple[int, int, int, int], enrollment: bool) -> Face:
        x1, y1, x2, y2 = box
        width, height = x2 - x1, y2 - y1
        if min(width, height) < (64 if enrollment else 40):
            return Face(box, "too_small")
        gray = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        if not 35 <= gray.mean() <= 228:
            return Face(box, "lighting")
        detail = cv2.resize(gray, (112, 112))
        if cv2.Laplacian(detail, cv2.CV_32F).var() < (28 if enrollment else 16):
            return Face(box, "blur")
        image_height, image_width = image.shape[:2]
        left, top = max(0, x1 - width // 3), max(0, y1 - height // 3)
        right, bottom = min(image_width, x2 + width // 3), min(image_height, y2 + height // 3)
        crop = image[top:bottom, left:right]
        crop_height, crop_width = crop.shape[:2]
        sample_width = max(160, min(384, math.ceil(crop_width / 32) * 32))
        sample_height = max(160, min(384, math.ceil(crop_height / 32) * 32))
        self.landmarks.setInputSize((sample_width, sample_height))
        _, landmarks = self.landmarks.detect(cv2.resize(crop, (sample_width, sample_height)))
        if landmarks is None:
            return Face(box, "landmarks")
        landmarks[:, :14:2] *= crop_width / sample_width
        landmarks[:, 1:14:2] *= crop_height / sample_height
        center = np.array([(x1 + x2) / 2 - left, (y1 + y2) / 2 - top])
        distances = np.linalg.norm(landmarks[:, :2] + landmarks[:, 2:4] / 2 - center, axis=1)
        keypoints = landmarks[int(np.argmin(distances))]
        if distances.min() > min(width, height) * 0.45:
            return Face(box, "landmarks")
        eye_x, eye_y = keypoints[4:6]
        second_x, second_y = keypoints[6:8]
        nose_x = keypoints[8]
        eye_distance = abs(second_x - eye_x)
        if enrollment and (
            abs(second_y - eye_y) > eye_distance * 0.45
            or abs(nose_x - (eye_x + second_x) / 2) > eye_distance * 0.40
        ):
            return Face(box, "pose")
        aligned = self.embedder.alignCrop(crop, keypoints)
        vector = self.embedder.feature(aligned).reshape(-1)
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm <= 0:
            return Face(box, "landmarks")
        return Face(box, vector=vector / norm)
