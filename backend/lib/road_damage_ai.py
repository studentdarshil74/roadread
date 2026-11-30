"""Road-damage-specific YOLO inference for RoadRead.

The primary checkpoint is a YOLOv8s or YOLO11 model trained on the RDD2022
road-damage taxonomy:
  D00: Longitudinal crack
  D10: Transverse crack
  D20: Alligator crack
  D40: Pothole

Supports both PyTorch (.pt) and ONNX (.onnx) checkpoints on CPU.
Configurable via environment variables:
  ROAD_DAMAGE_MODEL_PATH: Path to local .pt or .onnx checkpoint
  ROAD_DAMAGE_IMGSZ: Inference image size (default: 960 for pt, 640 for onnx)
  ROAD_DAMAGE_CONF: Base detector confidence floor (default: 0.10)
  ROAD_DAMAGE_IOU: NMS IoU threshold (default: 0.45)
  ROAD_DAMAGE_MAX_DET: Maximum detections to return (default: 300)
  ROAD_DAMAGE_FILTER: "off" (default) or "adaptive"
  ROAD_DAMAGE_CONF_D00: D00 confidence threshold (default: 0.22)
  ROAD_DAMAGE_CONF_D10: D10 confidence threshold (default: 0.22)
  ROAD_DAMAGE_CONF_D20: D20 confidence threshold (default: 0.22)
  ROAD_DAMAGE_CONF_D40: D40 confidence threshold (default: 0.14)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from threading import Lock

import numpy as np

logger = logging.getLogger(__name__)

MODEL_DIR = Path(__file__).resolve().parent.parent / "models" / "road_damage"
MODEL_PATH = Path(os.getenv("ROAD_DAMAGE_MODEL_PATH", MODEL_DIR / "yolov8s_rdd2022.pt"))
MODEL_URL = os.getenv(
    "ROAD_DAMAGE_MODEL_URL",
    "https://huggingface.co/SreekarAditya/yolo-rdd2022-benchmark/resolve/main/"
    "yolo-rdd2022-benchmark/yolov8s_seed0_best.pt?download=true",
)

_MODEL = None
_MODEL_LOCK = Lock()
_INFERENCE_LOCK = Lock()

CLASS_NAMES = {
    "D00": "Longitudinal crack",
    "D10": "Transverse crack",
    "D20": "Alligator crack",
    "D40": "Pothole",
}

# Baseline thresholds tuned on RDD validation data
CLASS_THRESHOLDS = {
    "D00": 0.22,
    "D10": 0.22,
    "D20": 0.22,
    "D40": 0.14,
}

# Taxonomy mappings for checkpoints with varying naming conventions
ALIASES = {
    "0": "D00", "1": "D10", "2": "D20", "3": "D40",
    "D00": "D00", "D10": "D10", "D20": "D20", "D40": "D40",
    "LONGITUDINAL CRACK": "D00", "LONGITUDINAL_CRACK": "D00",
    "TRANSVERSE CRACK": "D10", "TRANSVERSE_CRACK": "D10",
    "ALLIGATOR CRACK": "D20", "ALLIGATOR_CRACK": "D20",
    "ALLIGATOR/FATIGUE CRACK": "D20", "FATIGUE CRACK": "D20", "FATIGUE_CRACK": "D20",
    "POTHOLE": "D40",
}


def _download_model() -> None:
    """Download default model if missing. Does not reject nano checkpoints (<10MB)."""
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    if MODEL_PATH.is_file() and MODEL_PATH.stat().st_size > 0:
        return
    # If explicitly configured path is missing, fail clearly
    if os.getenv("ROAD_DAMAGE_MODEL_PATH"):
        raise FileNotFoundError(f"Configured checkpoint not found: {MODEL_PATH}")
    if not MODEL_URL:
        raise RuntimeError("ROAD_DAMAGE_MODEL_URL is not configured and no local checkpoint was supplied")

    import requests

    logger.info("Downloading RoadRead RDD2022 model to %s", MODEL_PATH)
    tmp = MODEL_PATH.with_suffix(".download")
    try:
        with requests.get(MODEL_URL, stream=True, timeout=(20, 300)) as response:
            response.raise_for_status()
            with open(tmp, "wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        handle.write(chunk)
        # Nano checkpoints are ~5-6 MB; only reject empty/truncated downloads
        if tmp.stat().st_size < 1_000_000:
            raise RuntimeError(f"Downloaded checkpoint is unexpectedly small ({tmp.stat().st_size} bytes)")
        tmp.replace(MODEL_PATH)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _ensure_model():
    global _MODEL
    if _MODEL is not None:
        return _MODEL
    with _MODEL_LOCK:
        if _MODEL is not None:
            return _MODEL
        try:
            from ultralytics import YOLO
        except Exception as exc:
            raise RuntimeError("Ultralytics is not installed. Run pip install -r requirements.txt") from exc
        try:
            _download_model()
        except Exception as exc:
            raise RuntimeError(
                f"Road-damage model is not available at {MODEL_PATH}. Ensure this machine has internet access "
                "or set ROAD_DAMAGE_MODEL_PATH to a valid local .pt or .onnx checkpoint."
            ) from exc

        _MODEL = YOLO(str(MODEL_PATH))
        logger.info("RoadRead RDD2022 model loaded from %s", MODEL_PATH)
        return _MODEL


def _normalise_class(raw_name: str, cls_id: int) -> str | None:
    """Map raw class identifier to RDD2022 code. Fails closed on COCO/unknown classes."""
    text = str(raw_name).strip().upper().replace("_", " ")
    if text in ALIASES:
        return ALIASES[text]
    # Only fall back to index if raw_name was purely numeric or empty
    if text.isdigit() or not text:
        return ALIASES.get(str(cls_id))
    # Explicitly fail closed on unknown text classes (e.g. COCO 'person', 'car')
    return None


def _inside_road_surface(
    cx: int, cy: int, h: int, w: int,
    road_mask: np.ndarray | None,
    bbox: tuple[int, int, int, int] | None = None,
) -> bool:
    """Optional adaptive road surface validation.
    
    No hardcoded fixed horizon or trapezoid margins. Empty or invalid masks fail open.
    Uses padded bounding box overlap rather than a single center point to avoid
    rejecting dark, water-filled, or boundary pothole craters.
    """
    if h <= 0 or w <= 0 or not (0 <= cx < w and 0 <= cy < h):
        return False
    if road_mask is None or road_mask.ndim != 2 or road_mask.shape != (h, w):
        return True
    mask = np.isfinite(road_mask) & (road_mask > 0)
    coverage = float(np.mean(mask))
    if coverage < 0.05 or coverage > 0.98:
        return True  # Mask failed or covers entire frame, fail open

    if bbox is None:
        bbox = (cx, cy, cx + 1, cy + 1)
    x1, y1, x2, y2 = bbox
    pad = max(2, int(round(min(h, w) * 0.04)))
    roi = mask[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
    return bool(roi.size and np.mean(roi) >= 0.01)


def _predict_damage_opencv(image: np.ndarray, road_mask: np.ndarray | None = None) -> list[dict]:
    """Lightweight OpenCV road-distress detector for low-memory hosts (e.g. Render 512MB free tier).

    Avoids importing PyTorch/Ultralytics (~500MB+ RAM) while detecting dark pothole depressions
    (D40) and high-density cracking clusters (D20/D00/D10) within the road surface.
    """
    import cv2

    h, w = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)

    # Build valid search mask (road_mask if provided and meaningful, else lower 65% road zone)
    if road_mask is not None and road_mask.shape == (h, w) and np.mean(road_mask > 0) > 0.05:
        roi_mask = (road_mask > 0).astype(np.uint8) * 255
    else:
        roi_mask = np.zeros((h, w), dtype=np.uint8)
        roi_mask[int(h * 0.35):int(h * 0.96), int(w * 0.05):int(w * 0.95)] = 255

    detections: list[dict] = []
    frame_area = max(1, w * h)

    # 1. Dark depression / pothole detection via morphological black-hat
    ksize = max(15, (min(w, h) // 28) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize))
    blackhat = cv2.morphologyEx(blur, cv2.MORPH_BLACKHAT, kernel)
    blackhat = cv2.bitwise_and(blackhat, roi_mask)

    mean_bh, std_bh = float(np.mean(blackhat)), float(np.std(blackhat))
    thresh_val = max(18.0, mean_bh + 2.2 * std_bh)
    _, bh_bin = cv2.threshold(blackhat, thresh_val, 255, cv2.THRESH_BINARY)
    bh_bin = cv2.morphologyEx(bh_bin, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))

    contours, _ = cv2.findContours(bh_bin, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area_ratio = (bw * bh) / frame_area
        if area_ratio < 0.0012 or area_ratio > 0.18:
            continue
        if bw < 16 or bh < 12 or max(bw / max(bh, 1), bh / max(bw, 1)) > 5.0:
            continue
        patch = blackhat[y:y + bh, x:x + bw]
        peak = float(np.percentile(patch, 90)) if patch.size else 0.0
        conf = float(np.clip(48.0 + (peak / max(thresh_val, 1.0)) * 22.0, 45.0, 92.0))
        detections.append({
            "code": "D40",
            "label": CLASS_NAMES["D40"],
            "confidence": round(conf, 1),
            "x1": x,
            "y1": y,
            "x2": x + bw,
            "y2": y + bh,
        })

    # 2. Cracking clusters via Canny edges
    edges = cv2.Canny(blur, 55, 145)
    edges = cv2.bitwise_and(edges, roi_mask)
    dilated = cv2.dilate(edges, np.ones((5, 5), np.uint8), iterations=2)
    c_contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in c_contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area_ratio = (bw * bh) / frame_area
        if area_ratio < 0.0025 or area_ratio > 0.20:
            continue
        if bw < 24 or bh < 20:
            continue
        edge_density = float(np.mean(edges[y:y + bh, x:x + bw] > 0))
        if edge_density < 0.06:
            continue
        # Skip if heavily overlapping an already-detected pothole
        overlaps = any(
            max(0, min(x + bw, d["x2"]) - max(x, d["x1"]))
            * max(0, min(y + bh, d["y2"]) - max(y, d["y1"]))
            > 0.4 * bw * bh
            for d in detections
        )
        if overlaps:
            continue
        if bh > bw * 1.45:
            code = "D00"
        elif bw > bh * 1.45:
            code = "D10"
        else:
            code = "D20"
        conf = float(np.clip(42.0 + edge_density * 180.0, 42.0, 86.0))
        detections.append({
            "code": code,
            "label": CLASS_NAMES[code],
            "confidence": round(conf, 1),
            "x1": x,
            "y1": y,
            "x2": x + bw,
            "y2": y + bh,
        })

    detections.sort(key=lambda d: d["confidence"], reverse=True)
    return detections[:8]


def predict_damage(image: np.ndarray, road_mask: np.ndarray | None = None) -> list[dict]:
    """Execute road damage detection on a single image.
    
    Returns list of dicts:
      code: "D00"|"D10"|"D20"|"D40"
      label: Human-readable class name
      confidence: Confidence percentage (0.0 to 100.0)
      x1, y1, x2, y2: Pixel bounding box coordinates
    """
    if image is None or image.ndim != 3 or image.shape[2] != 3 or image.size == 0:
        raise ValueError("Expected a nonempty HWC BGR image")

    mode = os.getenv("ROAD_DAMAGE_FILTER", "off").lower()
    if mode not in {"off", "adaptive"}:
        raise ValueError("ROAD_DAMAGE_FILTER must be 'off' or 'adaptive'")

    # On Render's 512MB free tier, PyTorch/Ultralytics exceeds RAM and causes 502 OOM kills.
    # Use fast OpenCV distress detection automatically unless ROAD_DAMAGE_FORCE_YOLO=1.
    if os.getenv("RENDER") and os.getenv("ROAD_DAMAGE_FORCE_YOLO") != "1":
        return _predict_damage_opencv(image, road_mask=road_mask)

    model = _ensure_model()

    thresholds = {
        code: float(os.getenv(f"ROAD_DAMAGE_CONF_{code}", str(value)))
        for code, value in CLASS_THRESHOLDS.items()
    }
    if any(not 0 <= value <= 1 for value in thresholds.values()):
        raise ValueError("Class thresholds must be between 0.0 and 1.0")

    # Set default imgsz: 416 on low-memory Render free tier, 640 for ONNX, 960 for local PyTorch
    if os.getenv("RENDER"):
        default_imgsz = "416"
    elif str(MODEL_PATH).lower().endswith(".onnx"):
        default_imgsz = "640"
    else:
        default_imgsz = "960"
    imgsz = int(os.getenv("ROAD_DAMAGE_IMGSZ", default_imgsz))
    conf_floor = min(float(os.getenv("ROAD_DAMAGE_CONF", "0.10")), min(thresholds.values()))
    iou_thresh = float(os.getenv("ROAD_DAMAGE_IOU", "0.45"))
    max_det = int(os.getenv("ROAD_DAMAGE_MAX_DET", "300"))

    with _INFERENCE_LOCK:
        import gc
        try:
            import torch
            if os.getenv("RENDER"):
                torch.set_num_threads(1)
            with torch.no_grad():
                results = model.predict(
                    source=image,
                    imgsz=imgsz,
                    conf=conf_floor,
                    iou=iou_thresh,
                    max_det=max_det,
                    verbose=False,
                    device="cpu",
                )
        finally:
            if os.getenv("RENDER"):
                gc.collect()

    if not results or results[0].boxes is None:
        return []

    result = results[0]
    names = getattr(result, "names", None) or getattr(model, "names", {})
    mapped = {
        int(k): _normalise_class(str(v), int(k))
        for k, v in (names.items() if isinstance(names, dict) else enumerate(names))
    }

    # Strict check: fail closed on incompatible/COCO models
    if set(mapped.values()) != set(CLASS_NAMES) or len(mapped) != 4:
        raise ValueError(
            f"Checkpoint classes incompatible with RDD2022 taxonomy. Expected D00..D40, got {names}"
        )

    h, w = image.shape[:2]
    detections: list[dict] = []

    for box in result.boxes:
        cls_id = int(box.cls[0])
        code = mapped.get(cls_id)
        if not code or code not in CLASS_NAMES:
            continue

        confidence = float(box.conf[0])
        if confidence < thresholds[code]:
            continue

        coords = np.asarray(box.xyxy[0].tolist(), dtype=float)
        if not np.all(np.isfinite(coords)):
            continue

        x1, y1, x2, y2 = [int(round(v)) for v in coords]
        x1, x2 = max(0, min(w, x1)), max(0, min(w, x2))
        y1, y2 = max(0, min(h, y1)), max(0, min(h, y2))
        bw, bh = x2 - x1, y2 - y1
        if bw <= 0 or bh <= 0:
            continue

        # Adaptive spatial filtering (only if explicitly enabled; off by default)
        if mode == "adaptive":
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            if not _inside_road_surface(cx, cy, h, w, road_mask, (x1, y1, x2, y2)):
                continue

        detections.append({
            "code": code,
            "label": CLASS_NAMES[code],
            "confidence": round(confidence * 100.0, 1),
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
        })

    # Return all valid detections sorted by confidence (no arbitrary 12-cap)
    return sorted(detections, key=lambda d: d["confidence"], reverse=True)
