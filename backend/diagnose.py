#!/usr/bin/env python3
"""Diagnostic CLI for RoadRead photo damage detection pipeline.

Audits and traces every detection candidate through each stage of the pipeline:
1. Raw model predictions (confidence floor >= 0.05 or configured conf)
2. Class normalization and per-class confidence thresholds
3. Edge/border artifact rejection
4. Road surface filtering (Off vs. Adaptive vs. Legacy Fixed-Corridor)

Saves annotated images and a comprehensive JSON audit report.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import cv2
import numpy as np

# Ensure backend directory is in python path
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from lib.road_damage_ai import (
    CLASS_NAMES,
    CLASS_THRESHOLDS,
    _ensure_model,
    _normalise_class,
    _inside_road_surface,
    MODEL_PATH,
)
from lib.cv_analysis import _detect_road_boundaries


def legacy_inside_road_surface(cx: int, cy: int, h: int, w: int, road_mask: np.ndarray | None) -> bool:
    """The legacy fixed-corridor trapezoid filter from earlier versions."""
    if cy < int(h * 0.22):
        return False
    t = np.clip((cy / max(h - 1, 1) - 0.22) / 0.78, 0.0, 1.0)
    left = w * (0.22 - 0.22 * t)
    right = w * (0.78 + 0.22 * t)
    if not (left <= cx <= right):
        return False
    if road_mask is not None:
        if not (0 <= cy < road_mask.shape[0] and 0 <= cx < road_mask.shape[1]):
            return False
        y_min, y_max = max(0, cy - 25), min(road_mask.shape[0], cy + 26)
        x_min, x_max = max(0, cx - 25), min(road_mask.shape[1], cx + 26)
        if np.count_nonzero(road_mask[y_min:y_max, x_min:x_max]) == 0:
            return False
    return True


def draw_detections(
    image: np.ndarray,
    boxes: list[dict],
    title: str,
    color_map: dict[str, tuple[int, int, int]] | None = None,
) -> np.ndarray:
    """Render bounding boxes with background badges and text onto image."""
    canvas = image.copy()
    h, w = canvas.shape[:2]
    if color_map is None:
        color_map = {
            "accepted": (80, 220, 120),    # Green
            "rejected_thresh": (60, 60, 220), # Red
            "rejected_geom": (0, 165, 255),   # Orange
            "raw": (240, 200, 100),           # Cyan/yellow
        }

    for box in boxes:
        x1, y1, x2, y2 = box["x1"], box["y1"], box["x2"], box["y2"]
        status = box.get("status", "raw")
        color = color_map.get(status, (200, 200, 200))
        label = f"{box.get('code', '?')} {box['label']} {box['confidence']:.1f}%"
        if "rejection_reason" in box and box["rejection_reason"]:
            label += f" [{box['rejection_reason']}]"

        # Bounding rect
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)

        # Label badge
        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = max(0.4, min(0.7, w / 1800.0))
        thickness = 1
        (txt_w, txt_h), baseline = cv2.getTextSize(label, font, font_scale, thickness)

        badge_y1 = max(0, y1 - txt_h - 8)
        badge_y2 = y1 if y1 - txt_h - 8 >= 0 else y1 + txt_h + 8
        badge_x2 = min(w, x1 + txt_w + 8)

        cv2.rectangle(canvas, (x1, badge_y1), (badge_x2, badge_y2), (20, 30, 25), -1)
        cv2.rectangle(canvas, (x1, badge_y1), (badge_x2, badge_y2), color, 1)
        text_y = badge_y2 - 4 if badge_y1 < y1 else badge_y2 - 4
        cv2.putText(canvas, label, (x1 + 4, text_y), font, font_scale, (240, 245, 240), thickness, cv2.LINE_AA)

    # Banner title
    banner_h = int(max(32, h * 0.04))
    cv2.rectangle(canvas, (0, 0), (w, banner_h), (10, 18, 15), -1)
    cv2.putText(
        canvas,
        title,
        (15, banner_h - 10),
        cv2.FONT_HERSHEY_SIMPLEX,
        max(0.5, banner_h / 55.0),
        (184, 233, 134),
        2,
        cv2.LINE_AA,
    )
    return canvas


def run_diagnostics(
    image_path: Path,
    output_dir: Path,
    filter_mode: str = "off",
    conf_floor: float = 0.05,
    imgsz: int = 960,
    iou_thresh: float = 0.45,
    max_det: int = 300,
) -> dict:
    image_path = Path(image_path).resolve()
    if not image_path.is_file():
        raise FileNotFoundError(f"Image not found: {image_path}")

    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    img = cv2.imread(str(image_path))
    if img is None:
        raise ValueError(f"Failed to read image at {image_path}")

    h, w = img.shape[:2]
    road_roi, boundary, boundary_conf, _ = _detect_road_boundaries(img)

    model = _ensure_model()
    names = getattr(model, "names", {})
    mapped = {
        int(k): _normalise_class(str(v), int(k))
        for k, v in (names.items() if isinstance(names, dict) else enumerate(names))
    }

    thresholds = {
        code: float(os.getenv(f"ROAD_DAMAGE_CONF_{code}", str(value)))
        for code, value in CLASS_THRESHOLDS.items()
    }

    # Run raw prediction at low confidence floor
    results = model.predict(
        source=img,
        imgsz=imgsz,
        conf=conf_floor,
        iou=iou_thresh,
        max_det=max_det,
        verbose=False,
        device="cpu",
    )

    raw_boxes_list = []
    if results and results[0].boxes is not None:
        raw_boxes_list = results[0].boxes

    candidates: list[dict] = []
    raw_detections: list[dict] = []
    post_thresh_detections: list[dict] = []
    final_detections: list[dict] = []
    legacy_accepted_detections: list[dict] = []

    for idx, box in enumerate(raw_boxes_list):
        cls_id = int(box.cls[0])
        raw_conf = float(box.conf[0])
        code = mapped.get(cls_id)
        label = CLASS_NAMES.get(code, f"Class_{cls_id}")
        coords = [int(round(v)) for v in box.xyxy[0].tolist()]
        x1, y1, x2, y2 = (
            max(0, min(w, coords[0])),
            max(0, min(h, coords[1])),
            max(0, min(w, coords[2])),
            max(0, min(h, coords[3])),
        )
        bw, bh = x2 - x1, y2 - y1
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2

        cand = {
            "index": idx,
            "code": code,
            "label": label,
            "cls_id": cls_id,
            "confidence": round(raw_conf * 100.0, 1),
            "raw_conf": round(raw_conf, 4),
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "cx": cx, "cy": cy, "bw": bw, "bh": bh,
            "status": "raw",
            "rejection_reason": "",
        }
        raw_detections.append(dict(cand))

        # Check class taxonomy
        if not code or code not in CLASS_NAMES:
            cand["status"] = "rejected_class"
            cand["rejection_reason"] = f"Class {cls_id} not in RDD taxonomy"
            candidates.append(cand)
            continue

        # Check class confidence threshold
        req_thresh = thresholds.get(code, 0.20)
        if raw_conf < req_thresh:
            cand["status"] = "rejected_thresh"
            cand["rejection_reason"] = f"conf {raw_conf:.3f} < threshold {req_thresh:.2f}"
            candidates.append(cand)
            continue

        post_thresh_detections.append(dict(cand))

        # Legacy fixed trapezoid check (for historical audit comparison only)
        legacy_pass = legacy_inside_road_surface(cx, cy, h, w, road_roi)
        if legacy_pass:
            legacy_accepted_detections.append(dict(cand))

        # Adaptive filter check if enabled (defaults to OFF; no arbitrary border stripping)
        if filter_mode == "adaptive":
            adaptive_pass = _inside_road_surface(cx, cy, h, w, road_roi, (x1, y1, x2, y2))
            if not adaptive_pass:
                cand["status"] = "rejected_geom"
                cand["rejection_reason"] = "Outside adaptive road mask"
                candidates.append(cand)
                continue

        cand["status"] = "accepted"
        final_detections.append(dict(cand))
        candidates.append(cand)

    # Save visual images
    raw_img = draw_detections(img, raw_detections, f"Stage 1: Raw Detections (conf >= {conf_floor}) [{len(raw_detections)} found]")
    thresh_img = draw_detections(img, post_thresh_detections, f"Stage 2: Post-Threshold (D40>={thresholds.get('D40')}, D00/D10/D20>={thresholds.get('D00')}) [{len(post_thresh_detections)} passed]")
    final_img = draw_detections(img, final_detections, f"Stage 3: Final Output (Filter={filter_mode}) [{len(final_detections)} detections]")

    # Create comparison image with all candidates labeled by status
    status_map = {
        "accepted": (80, 220, 120),
        "rejected_thresh": (60, 60, 220),
        "rejected_geom": (0, 165, 255),
        "rejected_border": (180, 100, 240),
        "rejected_class": (120, 120, 120),
    }
    comp_img = draw_detections(img, candidates, f"Diagnostic Audit: {image_path.name} (Accepted: {len(final_detections)}, Filtered: {len(candidates) - len(final_detections)})", status_map)

    cv2.imwrite(str(output_dir / "raw_predictions.jpg"), raw_img)
    cv2.imwrite(str(output_dir / "thresholded_predictions.jpg"), thresh_img)
    cv2.imwrite(str(output_dir / "final_predictions.jpg"), final_img)
    cv2.imwrite(str(output_dir / "comparison.jpg"), comp_img)

    model_sha256 = ""
    if MODEL_PATH.is_file():
        model_sha256 = hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest()

    report = {
        "timestamp": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "image": {
            "path": str(image_path),
            "filename": image_path.name,
            "width": w,
            "height": h,
        },
        "configuration": {
            "model_path": str(MODEL_PATH),
            "model_sha256": model_sha256,
            "filter_mode": filter_mode,
            "conf_floor": conf_floor,
            "thresholds": thresholds,
            "imgsz": imgsz,
            "iou_threshold": iou_thresh,
            "max_det": max_det,
        },
        "counts": {
            "raw_candidates_conf_ge_005": len(raw_detections),
            "raw_candidates_conf_ge_010": sum(1 for c in raw_detections if c["raw_conf"] >= 0.10),
            "post_threshold_candidates": len(post_thresh_detections),
            "final_accepted_candidates": len(final_detections),
            "legacy_corridor_accepted": len(legacy_accepted_detections),
        },
        "candidates": candidates,
        "outputs": {
            "raw_predictions": str(output_dir / "raw_predictions.jpg"),
            "thresholded_predictions": str(output_dir / "thresholded_predictions.jpg"),
            "final_predictions": str(output_dir / "final_predictions.jpg"),
            "comparison": str(output_dir / "comparison.jpg"),
        },
    }

    report_path = output_dir / "report.json"
    with open(report_path, "w") as f:
        json.dump(report, f, indent=2)

    return report


def main():
    parser = argparse.ArgumentParser(description="Diagnose RoadRead ML inference pipeline on an image")
    parser.add_argument("image", nargs="?", default="backend/uploads/e5d9c8a3-11db-4a99-8707-c4593e554cd0.jpg",
                        help="Path to image file to analyze")
    parser.add_argument("--mode", choices=["production", "exploratory"], default="production",
                        help="Diagnostic mode: production (conf_floor=0.10) or exploratory (conf_floor=0.05)")
    parser.add_argument("--filter", choices=["off", "adaptive"], default="off",
                        help="Road damage spatial filter mode (default: off)")
    parser.add_argument("--output-dir", default="diagnostics",
                        help="Directory to save diagnostic artifacts (default: diagnostics)")
    parser.add_argument("--conf", type=float, default=None,
                        help="Override raw candidate confidence floor (default: 0.10 for production, 0.05 for exploratory)")
    parser.add_argument("--imgsz", type=int, default=960,
                        help="Input image size (default: 960)")
    args = parser.parse_args()

    conf_floor = args.conf if args.conf is not None else (0.05 if args.mode == "exploratory" else 0.10)

    image_path = Path(args.image)
    if not image_path.exists():
        # Search in backend/uploads
        alt = BACKEND_DIR / "uploads" / image_path.name
        if alt.exists():
            image_path = alt
        else:
            print(f"Error: Image '{args.image}' not found.", file=sys.stderr)
            sys.exit(1)

    print(f"Running diagnosis on: {image_path}")
    print(f"Model path: {MODEL_PATH}")
    print(f"Filter mode: {args.filter}")
    print(f"Output directory: {args.output_dir}\n")

    report = run_diagnostics(
        image_path=image_path,
        output_dir=Path(args.output_dir),
        filter_mode=args.filter,
        conf_floor=conf_floor,
        imgsz=args.imgsz,
    )

    counts = report["counts"]
    print("=" * 60)
    print("DIAGNOSTIC PIPELINE AUDIT SUMMARY")
    print("=" * 60)
    print(f"Image Dimensions:             {report['image']['width']} x {report['image']['height']}")
    print(f"Raw Candidates (conf >= 0.05): {counts['raw_candidates_conf_ge_005']}")
    print(f"Raw Candidates (conf >= 0.10): {counts['raw_candidates_conf_ge_010']}")
    print(f"Post-Threshold Candidates:     {counts['post_threshold_candidates']}")
    print(f"Final Accepted (filter={args.filter}):  {counts['final_accepted_candidates']}")
    print(f"Legacy Corridor Filtered:      {counts['legacy_corridor_accepted']}")
    print("-" * 60)
    print("CANDIDATES BREAKDOWN:")
    for c in report["candidates"]:
        status_flag = "[ACCEPTED]" if c["status"] == "accepted" else f"[{c['status'].upper()}]"
        reason = f" - {c['rejection_reason']}" if c["rejection_reason"] else ""
        print(f"  Box #{c['index']}: {c['label']:<16} conf={c['confidence']:>4.1f}% box=[{c['x1']}, {c['y1']}, {c['x2']}, {c['y2']}] {status_flag}{reason}")
    print("=" * 60)
    report_path = Path(args.output_dir) / "report.json"
    print(f"Report saved to: {report_path}")
    print(f"Visual overlays saved to: {args.output_dir}/")


if __name__ == "__main__":
    main()
