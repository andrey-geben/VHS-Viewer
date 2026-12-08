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


def _draw_detection(image, bbox, text, color):
    """Рамка + подпись на русском (Pillow), с откатом на cv2."""
    try:
        from PIL import Image, ImageDraw, ImageFont

        rgb = Image.fromarray(image[:, :, ::-1])
        draw = ImageDraw.Draw(rgb)
        x, y, w, h = [int(v) for v in bbox]
        draw.rounded_rectangle([x, y, x + w, y + h], radius=8, outline=tuple(color), width=3)
        size = max(14, min(24, int(rgb.height * 0.028)))
        font_path = _font_path()
        font = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
        pad = 6
        try:
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
            tw, th = right - left, bottom - top
        except Exception:
            tw, th = len(text) * size // 2, size
        chip_x = x
        chip_y = max(0, y - th - pad * 2 - 2)
        draw.rounded_rectangle(
            [chip_x, chip_y, chip_x + tw + pad * 2, chip_y + th + pad * 2],
            radius=6,
            fill=tuple(color),
        )
        draw.text((chip_x + pad, chip_y + pad - top), text, font=font, fill=(6, 14, 18))
        return rgb[:, :, ::-1].copy()
    except Exception:
        import cv2

        x, y, w, h = [int(v) for v in bbox]
        cv2.rectangle(image, (x, y), (x + w, y + h), color, 3)
        cv2.putText(image, text, (x, max(24, y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.9, color, 2)
        return image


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
                    annotated = _draw_detection(annotated, bbox, text, color)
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
