"""Wspólne narzędzia detekcji: konwersja wyników YOLO, maskowanie, rysowanie ramek."""

from __future__ import annotations

from typing import Any, Iterable

import cv2
import numpy as np

# Numeracja zgodna z dataset_ui.yaml (klasy 6–8 to defekty wizualne).
BUG_CLASS_IDS: tuple[int, ...] = (6, 7, 8)

Detection = dict[str, Any]
Rect = dict[str, int]


def parse_classes(raw: str | None) -> list[int] | None:
    """`"6,7,8"` -> `[6, 7, 8]`; pusty napis / None -> None (wszystkie klasy)."""
    if not raw or not raw.strip():
        return None
    if raw.strip().lower() == "bugs":
        return list(BUG_CLASS_IDS)
    return [int(part) for part in raw.split(",") if part.strip()]


def is_bug(name: str) -> bool:
    return name.startswith("bug_")


def to_detections(result: Any, names: dict[int, str], width: int, height: int) -> list[Detection]:
    """Wynik Ultralytics -> lista detekcji z ramkami w procentach (format dashboardu)."""
    detections: list[Detection] = []
    for box in result.boxes:
        conf = float(box.conf[0])
        cls_id = int(box.cls[0])
        name = names[cls_id]
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        detections.append({
            "label": f"{name} ({int(conf * 100)}%)",
            "class": name,
            "class_id": cls_id,
            "is_bug": is_bug(name),
            "confidence": conf,
            "bbox": {
                "top": f"{(y1 / height) * 100:.2f}%",
                "left": f"{(x1 / width) * 100:.2f}%",
                "width": f"{((x2 - x1) / width) * 100:.2f}%",
                "height": f"{((y2 - y1) / height) * 100:.2f}%",
            },
            "xyxy": [round(x1), round(y1), round(x2), round(y2)],
        })
    return detections


def apply_mask(frame: np.ndarray, rects: Iterable[Rect], origin: tuple[int, int] = (0, 0)) -> np.ndarray:
    """Zaczernia prostokąty (współrzędne ekranu) na kopii klatki.

    `origin` to położenie lewego górnego rogu klatki na ekranie
    (monitor lub CAPTURE_REGION), więc maska działa też dla wycinków.
    """
    rects = list(rects)
    if not rects:
        return frame
    masked = frame.copy()
    h, w = masked.shape[:2]
    ox, oy = origin
    for r in rects:
        # Współrzędne ekranu -> współrzędne klatki, przycięte do jej rozmiaru.
        fx, fy = int(r["left"]) - ox, int(r["top"]) - oy
        x1, y1 = max(0, fx), max(0, fy)
        x2, y2 = min(w, fx + int(r["width"])), min(h, fy + int(r["height"]))
        if x2 > x1 and y2 > y1:
            masked[y1:y2, x1:x2] = 0
    return masked


def draw_detections(frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
    """Rysuje ramki na kopii obrazu: bugi na czerwono, elementy UI na turkusowo."""
    out = frame.copy()
    for det in detections:
        x1, y1, x2, y2 = det["xyxy"]
        color = (94, 63, 244) if det.get("is_bug") else (212, 182, 6)  # BGR
        thickness = 3 if det.get("is_bug") else 1
        cv2.rectangle(out, (x1, y1), (x2, y2), color, thickness)
        if det.get("is_bug"):
            label = det["label"]
            (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
            ty = max(th + 4, y1)
            cv2.rectangle(out, (x1, ty - th - 4), (x1 + tw + 4, ty), color, -1)
            cv2.putText(out, label, (x1 + 2, ty - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    return out
