import cv2
import numpy as np

from .settings import DEVICE, MODELS, OBJECT_MARGIN, OBJECT_THRESHOLD
from .vision import Face, GalleryEntry, match

OBJECT_WEIGHTS = "efficientnet_b0_rwightman-7f5810bc.pth"
CLASS_LABELS = {
    "person": "人", "car": "小汽车", "truck": "卡车", "bus": "公交车",
    "bicycle": "自行车", "bottle": "瓶子", "cup": "杯子", "book": "书",
    "cell phone": "手机", "laptop": "笔记本电脑", "teddy bear": "玩偶",
    "cat": "猫", "dog": "狗", "backpack": "背包",
}


def object_results(regions: list[Face], entries: list[GalleryEntry]) -> list[dict]:
    output: list[dict] = []
    whole_frame: dict | None = None
    found: set[str] = set()
    for region in regions:
        item = match(region, entries, OBJECT_THRESHOLD, OBJECT_MARGIN)
        if item["status"] == "candidate":
            key = item["subject_id"]
            if key not in found:
                found.add(key)
                output.append(item)
        elif region.detector_label:
            item.update(status="object_detected", message=region.detector_label)
            item.pop("score", None)
            output.append(item)
        elif whole_frame is None:
            whole_frame = item
    if output:
        return output
    if whole_frame:
        whole_frame.pop("box", None)
        return [whole_frame]
    return [{"status": "no_object", "message": "未检测到物体或匹配到档案"}]


class ObjectVision:
    def __init__(self):
        import torch
        from torchvision.models import efficientnet_b0
        from ultralytics import YOLO

        self.torch = torch
        device = f"cuda:{DEVICE}" if DEVICE.isdecimal() else DEVICE
        self.device = torch.device(device)
        self.detector = YOLO(MODELS / "yolo11n.pt", task="detect")
        model = efficientnet_b0(weights=None)
        model.load_state_dict(torch.load(MODELS / OBJECT_WEIGHTS, map_location="cpu", weights_only=True))
        self.features = model.features.eval().to(self.device)
        self.mean = torch.tensor([0.485, 0.456, 0.406], device=self.device).view(1, 3, 1, 1)
        self.std = torch.tensor([0.229, 0.224, 0.225], device=self.device).view(1, 3, 1, 1)
        self.inspect(np.zeros((240, 320, 3), dtype=np.uint8), with_gallery=True)

    def vectors(self, images: list[np.ndarray]) -> list[np.ndarray]:
        if not images:
            return []
        resized = []
        for image in images:
            height, width = image.shape[:2]
            scale = 224 / max(height, width)
            width, height = max(1, round(width * scale)), max(1, round(height * scale))
            image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
            image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            canvas = np.full((224, 224, 3), (124, 116, 104), dtype=np.uint8)
            x, y = (224 - width) // 2, (224 - height) // 2
            canvas[y:y + height, x:x + width] = image
            resized.append(canvas)
        torch = self.torch
        with torch.inference_mode():
            pixels = torch.from_numpy(np.stack(resized)).to(self.device).permute(0, 3, 1, 2)
            features = self.features((pixels.float() / 255 - self.mean) / self.std).mean(dim=(2, 3))
            return list(torch.nn.functional.normalize(features, dim=1).cpu().numpy())

    def enrollment(self, image: np.ndarray) -> Face:
        height, width = image.shape[:2]
        return Face((0, 0, width, height), vector=self.vectors([image])[0])

    def inspect(self, image: np.ndarray, *, with_gallery: bool) -> list[Face]:
        height, width = image.shape[:2]
        prediction = self.detector.predict(image, imgsz=640, conf=0.32, max_det=8, verbose=False,
                                           device=DEVICE)[0]
        regions: list[Face] = []
        for row in prediction.boxes.data.cpu().tolist():
            x1 = max(0, int(row[0]))
            y1 = max(0, int(row[1]))
            x2 = min(width, int(row[2]))
            y2 = min(height, int(row[3]))
            if x2 - x1 < 24 or y2 - y1 < 24:
                continue
            category = prediction.names[int(row[-1])]
            regions.append(Face((x1, y1, x2, y2), detector_label=CLASS_LABELS.get(category, category)))
        if with_gallery:
            regions.append(Face((0, 0, width, height)))
            size = round(min(width, height) * 0.72)
            x, y = (width - size) // 2, (height - size) // 2
            regions.append(Face((x, y, x + size, y + size)))
            crops = [image[y1:y2, x1:x2] for x1, y1, x2, y2 in (r.box for r in regions)]
            for region, vector in zip(regions, self.vectors(crops), strict=True):
                region.vector = vector
        return regions
