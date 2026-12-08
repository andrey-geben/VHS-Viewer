"""Запись событий (ALPR + объекты) в JSONL + снапшоты."""

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import requests

log = logging.getLogger(__name__)

CATEGORY_COLORS = {
    "plate": (0, 200, 0),
    "person": (0, 165, 255),
    "vehicle": (255, 100, 0),
    "animal": (0, 0, 220),
    "object": (200, 200, 200),
}



LABELS_RU = {
    "person": "Человек",
    "people": "Люди",
    "vehicle": "Автомобиль",
    "car": "Автомобиль",
    "truck": "Грузовик",
    "bus": "Автобус",
    "motorcycle": "Мотоцикл",
    "bicycle": "Велосипед",
    "plate": "Номер",
    "animal": "Животное",
    "dog": "Собака",
    "cat": "Кошка",
    "bag": "Сумка",
    "backpack": "Рюкзак",
    "object": "Объект",
}


def _label_ru(label: str, category: str = "") -> str:
    key = str(label or "").strip().lower()
    if key in LABELS_RU:
        return LABELS_RU[key]
    if category and str(category).lower() in LABELS_RU:
        return LABELS_RU[str(category).lower()]
    return str(label or "Объект")


def _font_path():
    candidates = [
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return ""



def _snapshot_options():
    """Настройки отрисовки снапшотов из viewer_config.yaml."""
    try:
        import yaml

        cfg_path = Path(__file__).resolve().parent.parent / "viewer_config.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig")) or {}
        analytics = cfg.get("analytics") or {}
        return {
            "style": str(analytics.get("snapshot_style") or "hybrid").lower(),
            "seg_threshold": float(analytics.get("snapshot_seg_threshold") or 0.6),
            "seg_model": str(analytics.get("snapshot_seg_model") or "yolov8n-seg.pt"),
        }
    except Exception:
        return {"style": "hybrid", "seg_threshold": 0.6, "seg_model": "yolov8n-seg.pt"}


_SEG_CACHE = {"model": None, "failed": False}


def _seg_model(name):
    if _SEG_CACHE["failed"]:
        return None
    if _SEG_CACHE["model"] is None:
        try:
            from ultralytics import YOLO

            _SEG_CACHE["model"] = YOLO(name)
        except Exception:
            _SEG_CACHE["failed"] = True
            return None
    return _SEG_CACHE["model"]


def _mask_polygon(frame, bbox, model_name):
    """Полигон силуэта объекта через YOLO-seg; None, если не удалось."""
    model = _seg_model(model_name)
    if model is None:
        return None
    try:
        result = model.predict(frame, imgsz=512, conf=0.35, verbose=False)[0]
        if result.masks is None:
            return None
        boxes = result.boxes
        best_index, best_iou = None, 0.0
        bx, by, bw, bh = [float(v) for v in bbox]
        for index, box in enumerate(boxes or []):
            x1, y1, x2, y2 = [float(v) for v in box.xyxy[0].tolist()]
            ix1, iy1 = max(bx, x1), max(by, y1)
            ix2, iy2 = min(bx + bw, x2), min(by + bh, y2)
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            union = bw * bh + (x2 - x1) * (y2 - y1) - inter
            iou = inter / union if union > 0 else 0.0
            if iou > best_iou:
                best_iou, best_index = iou, index
        if best_index is None or best_iou < 0.2:
            return None
        polygons = result.masks.xy[best_index]
        if polygons is None or len(polygons) < 3:
            return None
        return [[int(x), int(y)] for x, y in polygons]
    except Exception:
        return None



def _all_objects(frame, model_name):
    """Все найденные объекты кадра: полигоны масок (для режима all)."""
    model = _seg_model(model_name)
    if model is None:
        return []
    try:
        result = model.predict(frame, imgsz=640, conf=0.35, verbose=False)[0]
        objects = []
        if result.masks is None:
            return objects
        for index, box in enumerate(result.boxes or []):
            polygon = result.masks.xy[index]
            if polygon is None or len(polygon) < 3:
                continue
            objects.append({
                "polygon": [[int(px), int(py)] for px, py in polygon],
                "confidence": float(box.conf[0]) if box.conf is not None else 0.0,
                "class": int(box.cls[0]) if box.cls is not None else -1,
                "bbox": [int(v) for v in box.xyxy[0].tolist()],
            })
        return objects
    except Exception:
        return []


def _draw_corners(draw, bbox, color):
    x, y, w, h = [int(v) for v in bbox]
    length = max(18, min(w, h) // 4)
    width = 3
    arms = (
        (x, y, x + length, y + width),
        (x, y, x + width, y + length),
        (x + w - length, y, x + w, y + width),
        (x + w - width, y, x + w, y + length),
        (x, y + h - width, x + length, y + h),
        (x, y + h - length, x + width, y + h),
        (x + w - length, y + h - width, x + w, y + h),
        (x + w - width, y + h - length, x + w, y + h),
    )
    for rect in arms:
        draw.rectangle(rect, fill=tuple(color))


def _draw_detection(image, bbox, text, color, mask=None, others=None):
    """Уголки/силуэт (cv2) + подпись на русском (Pillow)."""
    import cv2
    import numpy as np

    out = image.copy()
    x, y, w, h = [int(v) for v in bbox]
    color_bgr = tuple(int(v) for v in color)
    for polygon in (others or []):
        if polygon and len(polygon) >= 3:
            points = np.array([[int(px), int(py)] for px, py in polygon], dtype=np.int32)
            cv2.polylines(out, [points], True, (150, 170, 180), 2, cv2.LINE_AA)
    if mask and len(mask) >= 3:
        points = np.array([[int(px), int(py)] for px, py in mask], dtype=np.int32)
        fill = out.copy()
        cv2.fillPoly(fill, [points], color_bgr)
        out = cv2.addWeighted(fill, 0.28, out, 0.72, 0)
        cv2.polylines(out, [points], True, color_bgr, 3)
    else:
        length = max(18, min(w, h) // 4)
        segments = (
            ((x, y), (x + length, y)),
            ((x, y), (x, y + length)),
            ((x + w - length, y), (x + w, y)),
            ((x + w, y), (x + w, y + length)),
            ((x, y + h - length), (x, y + h)),
            ((x, y + h), (x + length, y + h)),
            ((x + w - length, y + h), (x + w, y + h)),
            ((x + w, y + h - length), (x + w, y + h)),
        )
        for first, second in segments:
            cv2.line(out, first, second, color_bgr, 3, cv2.LINE_AA)

    try:
        from PIL import Image, ImageDraw, ImageFont

        rgb = Image.fromarray(out[:, :, ::-1])
        draw = ImageDraw.Draw(rgb)
        size = max(14, min(24, int(rgb.height * 0.028)))
        font_path = _font_path()
        font = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
        pad = 6
        try:
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
            tw, th = right - left, bottom - top
        except Exception:
            tw, th = len(text) * size // 2, size
        chip_w, chip_h = tw + pad * 2, th + pad * 2
        chip_x = max(0, min(x, rgb.width - chip_w))
        chip_y = max(0, min(y - chip_h - 2, rgb.height - chip_h))
        chip_color = (color_bgr[2], color_bgr[1], color_bgr[0])
        draw.rounded_rectangle([chip_x, chip_y, chip_x + chip_w, chip_y + chip_h],
                               radius=6, fill=chip_color)
        draw.text((chip_x + pad, chip_y + pad - top), text, font=font, fill=(6, 14, 18))
        return rgb[:, :, ::-1].copy()
    except Exception:
        import cv2

        cv2.putText(out, text, (x, max(22, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.8, color_bgr, 2, cv2.LINE_AA)
        return out

class EventWriter:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.log_dir / "alpr_events.jsonl"
        self.snapshot_dir = self.log_dir / "snapshots"
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        log.info(f"EventWriter: jsonl={self.jsonl_path}, snapshots={self.snapshot_dir}")

    def _security_map(self) -> dict:
        path = self.log_dir / "security_map.json"
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def add(self, stream: dict, detection: dict, frame) -> str | None:
        ts = time.time()
        iso = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        camera_id = stream.get("id", "unknown")
        camera_name = stream.get("name", camera_id)
        mapping = self._security_map().get(str(camera_id), {})
        category = detection.get("category") or ("plate" if detection.get("plate") else "object")
        label = detection.get("label") or detection.get("plate") or "?"
        plate = detection.get("plate")
        conf = float(detection.get("confidence", 0.0))

        snapshot_rel = None
        if frame is not None:
            try:
                annotated = frame.copy()
                bbox = detection.get("bbox")
                if bbox:
                    color = CATEGORY_COLORS.get(category, (200, 200, 200))
                    text = _label_ru(label, category)
                    if conf:
                        text = "%s %d%%" % (text, int(round(conf * 100)))
                    options = _snapshot_options()
                    mask = None
                    others = []
                    style = options["style"]
                    if style == "all":
                        objects = _all_objects(annotated, options["seg_model"])
                        best, best_iou = None, 0.0
                        bx, by, bw, bh = [float(v) for v in bbox]
                        for item in objects:
                            x1, y1, x2, y2 = item["bbox"]
                            ix1, iy1 = max(bx, x1), max(by, y1)
                            ix2, iy2 = min(bx + bw, x2), min(by + bh, y2)
                            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                            union = bw * bh + (x2 - x1) * (y2 - y1) - inter
                            iou = inter / union if union > 0 else 0.0
                            if iou > best_iou:
                                best, best_iou = item, iou
                        if best is not None and best_iou >= 0.2:
                            mask = best["polygon"]
                        others = [item["polygon"] for item in objects if item is not best]
                        if not objects:
                            style = "box"
                    elif style == "hybrid" and conf >= options["seg_threshold"]:
                        mask = _mask_polygon(annotated, bbox, options["seg_model"])
                    annotated = _draw_detection(annotated, bbox, text, color, mask=mask, others=others)
                safe = "".join(c for c in label if c.isalnum()) or "x"
                fname = f"{int(ts * 1000)}_{camera_id}_{safe}.jpg"
                fpath = self.snapshot_dir / fname
                cv2.imwrite(
                    str(fpath),
                    annotated,
                    [cv2.IMWRITE_JPEG_QUALITY, 85],
                )
                snapshot_rel = f"snapshots/{fname}"
            except Exception:
                log.exception("не удалось сохранить снапшот")

        event = {
            "ts": ts,
            "iso": iso,
            "camera_id": mapping.get("camera_ref") or camera_id,
            "stream_id": camera_id,
            "camera_ref": mapping.get("camera_ref") or camera_id,
            "zone_id": mapping.get("zone_id"),
            "zone_name": mapping.get("zone_name"),
            "camera_name": camera_name,
            "category": category,
            "label": label,
            "label_ru": _label_ru(label, category),
            "plate": plate,
            "confidence": round(conf, 3),
            "snapshot": snapshot_rel,
        }

        with self._lock:
            try:
                with open(self.jsonl_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
            except Exception:
                log.exception("не удалось записать событие в JSONL")

        # Передача события в VHS-Security. Не блокируем аналитику сетью.
        if os.environ.get("VHS_SECURITY_EVENTS_URL"):
            threading.Thread(
                target=self._forward_security, args=(event,), daemon=True,
            ).start()

        return snapshot_rel

    @staticmethod
    def _forward_security(event: dict) -> None:
        url = os.environ.get("VHS_SECURITY_EVENTS_URL", "").strip()
        token = os.environ.get("VHS_SECURITY_INGEST_TOKEN", "").strip()
        if not url:
            return
        try:
            requests.post(
                url,
                json=event,
                headers={
                    "X-VHS-Key": token,
                    "X-VHS-Service": "viewer",
                    "X-Ingest-Token": token,
                },
                timeout=2,
            )
        except Exception as exc:
            log.debug("VHS-Security event forward failed: %s", exc)
