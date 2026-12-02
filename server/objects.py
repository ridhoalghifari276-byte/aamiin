"""Live YOLO object detection via ai-service /detect (YOLOv8n ONNX)."""
from __future__ import annotations

import os
import queue
import threading
import time
from collections import defaultdict
from typing import Any

PRIORITY_LABELS = {
    "person",
    "car",
    "truck",
    "bus",
    "motorcycle",
    "bicycle",
    "backpack",
    "suitcase",
    "knife",
    "cell phone",
}

PERSON_LABELS = {"person", "pedestrian", "man", "woman", "boy", "girl"}


def _box_iou(a: list, b: list) -> float:
    ax, ay, aw, ah = [float(v) for v in a[:4]]
    bx, by, bw, bh = [float(v) for v in b[:4]]
    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _face_inside_person(face: list, person: list) -> float:
    """How much of the face box sits inside the YOLO person box (0..1)."""
    fx, fy, fw, fh = [float(v) for v in face[:4]]
    px, py, pw, ph = [float(v) for v in person[:4]]
    if fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
        return 0.0
    cx, cy = fx + fw * 0.5, fy + fh * 0.5
    if not (px <= cx <= px + pw and py <= cy <= py + ph):
        return 0.0
    x1, y1 = max(fx, px), max(fy, py)
    x2, y2 = min(fx + fw, px + pw), min(fy + fh, py + ph)
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    return inter / (fw * fh)


def relabel_persons_with_faces(
    object_overlay: dict[str, Any],
    face_overlay: dict[str, Any] | None,
    *,
    min_score: float = 0.18,
) -> dict[str, Any]:
    """Replace YOLO 'person' labels with registered face names when boxes overlap."""
    if not object_overlay:
        return object_overlay or {}
    out = dict(object_overlay)
    labels = list(out.get("labels") or [])
    boxes = list(out.get("bboxes") or [])
    if not labels or not boxes or not face_overlay:
        return out
    face_boxes = list(face_overlay.get("bboxes") or [])
    face_names = list(face_overlay.get("names") or [])
    if not face_boxes:
        return out

    named: list[tuple[list, str]] = []
    for i, fb in enumerate(face_boxes):
        name = face_names[i] if i < len(face_names) else None
        name = str(name or "").strip()
        if not name or name.lower() in ("unknown", "unk", "?", "none", "null"):
            continue
        if len(fb) < 4:
            continue
        named.append((fb, name))
    if not named:
        return out

    used_faces: set[int] = set()
    for i, label in enumerate(labels):
        if i >= len(boxes):
            break
        if str(label or "").strip().lower() not in PERSON_LABELS:
            continue
        person = boxes[i]
        best_j = -1
        best = min_score
        for j, (fb, _name) in enumerate(named):
            if j in used_faces:
                continue
            score = max(_box_iou(person, fb), _face_inside_person(fb, person))
            if score > best:
                best = score
                best_j = j
        if best_j >= 0:
            labels[i] = named[best_j][1]
            used_faces.add(best_j)
    out["labels"] = labels
    return out


class ObjectEngine:
    """Periodic object detection per bodycam device against AI_URL/detect."""

    def __init__(self):
        self.enabled: dict[str, bool] = defaultdict(lambda: True)
        self._watch: dict[str, float] = {}
        self.watch_sec = 8.0
        self.live_bboxes: dict[str, list] = defaultdict(list)
        self.live_scores: dict[str, list] = defaultdict(list)
        self.live_labels: dict[str, list] = defaultdict(list)
        self.live_priority: dict[str, list] = defaultdict(list)
        self.live_size: dict[str, tuple] = {}
        self.live_engine: dict[str, str] = {}
        self._q: queue.Queue = queue.Queue(maxsize=1)
        self._lock = threading.RLock()
        self.ai_url = (os.getenv("AI_URL") or os.getenv("AI_SERVICE_URL") or "").rstrip("/")
        self._http = None
        if self.ai_url:
            import httpx

            self._http = httpx.Client(timeout=6.0)
            print(f"[objects] YOLO via {self.ai_url}/detect", flush=True)
        else:
            print("[objects] AI_URL not set — object detection disabled", flush=True)
        self._worker = threading.Thread(target=self._loop, name="object-worker", daemon=True)
        self._worker.start()

    def set_enabled(self, device: str, on: bool):
        self.enabled[device] = bool(on)
        if not on:
            self._clear_live(device)

    def note_watch(self, device: str, on: bool):
        device = (device or "").strip()
        if not device:
            return
        with self._lock:
            if on:
                self._watch[device] = time.time()
                self.enabled[device] = True
            else:
                self._watch[device] = 0.0
                self.enabled[device] = False
                self._clear_live(device)

    def watching(self, device: str) -> bool:
        if not self.ai_url or self._http is None:
            return False
        with self._lock:
            explicit = self._watch.get(device)
            if explicit is None:
                return bool(self.enabled.get(device, True))
            if explicit == 0.0:
                return False
            if (time.time() - explicit) > self.watch_sec:
                return bool(self.enabled.get(device, True))
            return bool(self.enabled.get(device, False))

    def submit(self, device: str, jpeg: bytes):
        if not self.watching(device):
            return
        try:
            self._q.put_nowait((device, jpeg, time.time()))
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait((device, jpeg, time.time()))
            except queue.Full:
                pass

    def live_overlay(self, device: str) -> dict:
        with self._lock:
            return {
                "enabled": self.watching(device),
                "bboxes": list(self.live_bboxes.get(device, [])),
                "scores": list(self.live_scores.get(device, [])),
                "labels": list(self.live_labels.get(device, [])),
                "priority": list(self.live_priority.get(device, [])),
                "frame": list(self.live_size.get(device, (0, 0))),
                "engine": self.live_engine.get(device, ""),
            }

    def status(self, device: str | None = None) -> dict:
        with self._lock:
            if device:
                return {
                    "enabled": self.watching(device),
                    "bboxes": list(self.live_bboxes.get(device, [])),
                    "scores": list(self.live_scores.get(device, [])),
                    "labels": list(self.live_labels.get(device, [])),
                    "priority": list(self.live_priority.get(device, [])),
                    "frame": list(self.live_size.get(device, (0, 0))),
                    "engine": self.live_engine.get(device, ""),
                    "ai_url": bool(self.ai_url),
                }
            return {
                "ai_url": bool(self.ai_url),
                "devices": sorted(
                    {d for d, boxes in self.live_bboxes.items() if boxes}
                    | {d for d, on in self.enabled.items() if on}
                ),
            }

    def list_detections(self, device: str | None = None) -> list[dict]:
        with self._lock:
            devices = [device] if device else sorted(self.live_bboxes.keys())
            out: list[dict] = []
            for dev in devices:
                if not dev:
                    continue
                boxes = self.live_bboxes.get(dev, [])
                scores = self.live_scores.get(dev, [])
                labels = self.live_labels.get(dev, [])
                pri = self.live_priority.get(dev, [])
                for i, bbox in enumerate(boxes):
                    out.append(
                        {
                            "device": dev,
                            "label": labels[i] if i < len(labels) else "object",
                            "score": scores[i] if i < len(scores) else 0.0,
                            "bbox": bbox,
                            "priority": bool(pri[i]) if i < len(pri) else False,
                        }
                    )
            return out

    def _clear_live(self, device: str):
        self.live_bboxes[device] = []
        self.live_scores[device] = []
        self.live_labels[device] = []
        self.live_priority[device] = []

    def _loop(self):
        while True:
            device, jpeg, _ts = self._q.get()
            try:
                self._process(device, jpeg)
            except Exception as e:
                print(f"[objects] process error: {e}", flush=True)

    def _detect(self, jpeg: bytes) -> tuple[list[dict[str, Any]], tuple[int, int], str]:
        if not self._http or not self.ai_url:
            return [], (0, 0), ""
        resp = self._http.post(
            f"{self.ai_url}/detect",
            files={"file": ("frame.jpg", jpeg, "image/jpeg")},
        )
        resp.raise_for_status()
        data = resp.json()
        # ai-service does not return width/height on /detect; infer from image if needed
        detections = data.get("detections") or []
        engine = str(data.get("engine") or "yolo")
        out: list[dict[str, Any]] = []
        for det in detections:
            bbox = det.get("bbox") or []
            if len(bbox) < 4:
                continue
            x, y, w, h = [float(v) for v in bbox[:4]]
            if w < 4 or h < 4:
                continue
            label = str(det.get("label") or "object").strip() or "object"
            label_key = label.lower()
            priority = bool(det.get("priority")) or label_key in PRIORITY_LABELS
            out.append(
                {
                    "bbox": [int(x), int(y), int(w), int(h)],
                    "score": float(det.get("confidence") or 0),
                    "label": label,
                    "priority": priority,
                }
            )
        out.sort(key=lambda t: (t["priority"], t["score"]), reverse=True)
        return out[:20], (0, 0), engine

    def _frame_size(self, jpeg: bytes) -> tuple[int, int]:
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(jpeg, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                return (0, 0)
            h, w = img.shape[:2]
            return (int(w), int(h))
        except Exception:
            return (0, 0)

    def _process(self, device: str, jpeg: bytes):
        try:
            detected, _wh, engine = self._detect(jpeg)
        except Exception as e:
            print(f"[objects] detect error: {e}", flush=True)
            return
        fw, fh = self._frame_size(jpeg)
        boxes = [d["bbox"] for d in detected]
        scores = [round(float(d["score"]), 3) for d in detected]
        labels = [d["label"] for d in detected]
        priority = [bool(d["priority"]) for d in detected]
        with self._lock:
            self.live_bboxes[device] = boxes
            self.live_scores[device] = scores
            self.live_labels[device] = labels
            self.live_priority[device] = priority
            if fw and fh:
                self.live_size[device] = (fw, fh)
            self.live_engine[device] = engine
