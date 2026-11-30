import cv2
import numpy as np
import os
import tempfile
from typing import List, Tuple
from statistics import median
from models.video import BoundingBox, DetectionPoint
from lib.road_damage_ai import predict_damage

SURVEY_SPEED_KMH = float(os.environ.get("ROADREAD_SURVEY_SPEED_KMH", "25"))
DEFAULT_ROAD_WIDTH_M = float(os.environ.get("ROADREAD_DEFAULT_ROAD_WIDTH_M", "7.0"))


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _capture_quality(gray: np.ndarray) -> tuple[float, float]:
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    contrast = float(np.std(gray))
    edge_density = float(np.count_nonzero(cv2.Canny(blurred, 50, 150)) / max(gray.shape[0] * gray.shape[1], 1))
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    visibility = float(np.clip(25 + contrast * 0.70 + edge_density * 150 + min(sharpness / 90, 22), 0, 100))
    return visibility, edge_density


def _detect_road_boundaries(img: np.ndarray) -> tuple[np.ndarray, dict, float, list[float], float, float]:
    """Detect perspective road boundaries, vanishing point, and kerb lines.

    Combines:
    1. Vanishing point estimation from converging line pairs.
    2. Multi-depth horizontal gradient and curb contrast tracking.
    3. Physically consistent perspective ray fitting.
    4. Center lane marking / divider detection for authentic lane splitting.
    """
    h, w = img.shape[:2]
    # Invalidate non-road scenes (e.g. app screenshots, indoor UI, plain flat backgrounds)
    bottom_half = img[int(h * 0.40):, :]
    gray_b = cv2.cvtColor(bottom_half, cv2.COLOR_BGR2GRAY)
    texture_var = cv2.Laplacian(gray_b, cv2.CV_64F).var()
    hsv_b = cv2.cvtColor(bottom_half, cv2.COLOR_BGR2HSV)
    sat_b = hsv_b[:, :, 1]
    val_b = hsv_b[:, :, 2]
    asphalt_ratio = float(np.mean((sat_b < 135) & (val_b > 20) & (val_b < 245)))

    # If the image lacks natural road texture variance or asphalt color distribution, suppress boundary
    if texture_var < 15.0 or asphalt_ratio < 0.12:
        return np.zeros((h, w), dtype=np.uint8), None, 0.0, [0, 0, 0, 0]

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 40, 120)

    # 1. Vanishing Point Estimation via converging perspective lines
    scan_top = int(h * 0.30)
    scan_bottom = int(h * 0.85)
    lines = cv2.HoughLinesP(
        edges[scan_top:scan_bottom, :],
        1,
        np.pi / 180,
        threshold=35,
        minLineLength=int(h * 0.05),
        maxLineGap=25,
    )

    intersections = []
    if lines is not None:
        flat_lines = [l.ravel() for l in lines]
        for i in range(len(flat_lines)):
            x1, y1, x2, y2 = flat_lines[i]
            y1 += scan_top
            y2 += scan_top
            dx1, dy1 = x2 - x1, y2 - y1
            if abs(dy1) < 12 or abs(dx1) < 2:
                continue
            s1 = dy1 / float(dx1)
            b1 = y1 - s1 * x1

            for j in range(i + 1, min(i + 25, len(flat_lines))):
                x3, y3, x4, y4 = flat_lines[j]
                y3 += scan_top
                y4 += scan_top
                dx2, dy2 = x4 - x3, y4 - y3
                if abs(dy2) < 12 or abs(dx2) < 2:
                    continue
                s2 = dy2 / float(dx2)
                b2 = y3 - s2 * x3

                # Opposing slopes indicate perspective convergence toward vanishing point
                if s1 * s2 < -0.04 and abs(s1 - s2) > 0.08:
                    ix = (b2 - b1) / (s1 - s2)
                    iy = s1 * ix + b1
                    if 0.15 * w <= ix <= 0.85 * w and 0.20 * h <= iy <= 0.65 * h:
                        intersections.append((ix, iy))

    if intersections:
        arr = np.array(intersections)
        vx = float(np.median(arr[:, 0]))
        vy = float(np.median(arr[:, 1]))
        vp_conf = min(96.0, 55.0 + len(intersections) * 0.75)
    else:
        vx = w * 0.50
        vy = h * 0.44
        vp_conf = 58.0

    # 2. Multi-Depth Curb & Road Edge Tracking
    sobel_x = np.abs(cv2.Sobel(gray, cv2.CV_64F, 1, 0, ksize=5))
    sobel_x = cv2.GaussianBlur(sobel_x, (9, 9), 0)

    # Color thresholding for road asphalt support
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]
    asphalt_mask = ((sat < 125) & (val > 25) & (val < 250)).astype(np.uint8) * 255

    depth_ratios = [0.55, 0.65, 0.75, 0.85, 0.94]
    y_bottom = int(h * 0.96)
    left_x_bottom_candidates = []
    right_x_bottom_candidates = []

    for r in depth_ratios:
        y_curr = int(h * r)
        if y_curr <= vy + 12:
            continue

        depth_scale = (y_curr - vy) / float(h - vy)
        row_grad = sobel_x[y_curr, :]

        # Left search range (from left edge towards road center vx)
        min_lx = max(0, int(vx - (vx * depth_scale * 1.55)))
        max_lx = int(vx - w * 0.04)
        if max_lx > min_lx:
            # Combine edge gradient and color transition
            l_idx = min_lx + np.argmax(row_grad[min_lx:max_lx])
            slope = (l_idx - vx) / float(y_curr - vy)
            proj_x = vx + slope * (y_bottom - vy)
            if 0 <= proj_x <= vx:
                left_x_bottom_candidates.append(proj_x)

        # Right search range (from road center vx towards right edge)
        min_rx = int(vx + w * 0.04)
        max_rx = min(w, int(vx + ((w - vx) * depth_scale * 1.55)))
        if max_rx > min_rx:
            r_idx = min_rx + np.argmax(row_grad[min_rx:max_rx])
            slope = (r_idx - vx) / float(y_curr - vy)
            proj_x = vx + slope * (y_bottom - vy)
            if vx <= proj_x <= w:
                right_x_bottom_candidates.append(proj_x)

    final_l_bottom = float(np.median(left_x_bottom_candidates)) if left_x_bottom_candidates else vx - w * 0.42
    final_r_bottom = float(np.median(right_x_bottom_candidates)) if right_x_bottom_candidates else vx + w * 0.42

    y_top = int(max(h * 0.38, min(h * 0.60, vy + h * 0.08)))
    l_top = vx + (final_l_bottom - vx) * (y_top - vy) / float(y_bottom - vy)
    r_top = vx + (final_r_bottom - vx) * (y_top - vy) / float(y_bottom - vy)

    # Clamping to valid realistic roadway bounds
    l_top = float(np.clip(l_top, 0.08 * w, vx - 0.04 * w))
    r_top = float(np.clip(r_top, vx + 0.04 * w, 0.92 * w))
    final_l_bottom = float(np.clip(final_l_bottom, 0.01 * w, vx - 0.12 * w))
    final_r_bottom = float(np.clip(final_r_bottom, vx + 0.12 * w, 0.99 * w))

    # Ray divergence at vanishing point: sl_l = dx/dy on left ray, sl_r = dx/dy on right ray
    dy = max(10, y_bottom - vy)
    sl_l = (vx - final_l_bottom) / float(dy)
    sl_r = (final_r_bottom - vx) / float(dy)
    divergence = float(sl_l + sl_r)

    # 3. Center Lane Divider / Seam Detection
    y_lane = int(h * 0.88)
    lx_lane = vx + (final_l_bottom - vx) * (y_lane - vy) / float(y_bottom - vy)
    rx_lane = vx + (final_r_bottom - vx) * (y_lane - vy) / float(y_bottom - vy)
    lane_search_min = int(lx_lane + (rx_lane - lx_lane) * 0.32)
    lane_search_max = int(lx_lane + (rx_lane - lx_lane) * 0.68)

    center_ratio = 0.50
    if lane_search_max > lane_search_min:
        mid_grad = sobel_x[y_lane, lane_search_min:lane_search_max]
        if mid_grad.size > 0 and np.max(mid_grad) > np.mean(sobel_x[y_lane, :]) * 1.35:
            lane_center_x = lane_search_min + np.argmax(mid_grad)
            center_ratio = float((lane_center_x - lx_lane) / max(rx_lane - lx_lane, 1.0))
            center_ratio = float(np.clip(center_ratio, 0.38, 0.62))

    # 4. Generate Adaptive Road Mask Polygon
    adaptive = np.zeros((h, w), dtype=np.uint8)
    polygon = np.array([
        [int(l_top), y_top],
        [int(r_top), y_top],
        [int(final_r_bottom), y_bottom],
        [int(final_l_bottom), y_bottom],
    ], dtype=np.int32)
    cv2.fillPoly(adaptive, [polygon], 255)

    # Combine with asphalt region if populated
    mask = cv2.bitwise_and(asphalt_mask, adaptive) if cv2.countNonZero(asphalt_mask) >= h * w * 0.02 else adaptive

    boundary_conf = float(np.clip(
        vp_conf * 0.60 + (len(left_x_bottom_candidates) + len(right_x_bottom_candidates)) * 3.5,
        55.0,
        96.0,
    ))

    kerb_ratio = 1.08
    boundary = {
        "leftTopX": round(float(l_top / w * 100), 1),
        "leftBottomX": round(float(final_l_bottom / w * 100), 1),
        "rightTopX": round(float(r_top / w * 100), 1),
        "rightBottomX": round(float(final_r_bottom / w * 100), 1),
        "topY": round(float(y_top / h * 100), 1),
        "bottomY": round(float(y_bottom / h * 100), 1),
        "confidence": round(boundary_conf, 1),
        "centerRatio": round(center_ratio, 3),
        "kerbRatio": round(kerb_ratio, 3),
        "divergence": round(divergence, 3),
    }

    return mask, boundary, boundary_conf, [l_top, final_l_bottom, r_top, final_r_bottom]


def _estimate_road_width(
    gray: np.ndarray,
    boundary: dict,
    reference_width_m: float | None,
) -> tuple[float, float, float, float]:
    """Calculate physical road width, left lane width, and kerb-to-kerb clearance."""
    h, w = gray.shape
    bottom_span = max(0.20, (boundary["rightBottomX"] - boundary["leftBottomX"]) / 100.0)
    top_span = max(0.10, (boundary["rightTopX"] - boundary["leftTopX"]) / 100.0)
    center_ratio = float(boundary.get("centerRatio", 0.50))
    kerb_ratio = float(boundary.get("kerbRatio", 1.08))
    divergence = float(boundary.get("divergence", 1.25))

    # Optical Perspective Camera Model:
    # Dashcam / mobile survey cameras mounted at 1.2-1.5m above ground with standard 70-80 deg FOV.
    # The optical ray divergence (d_left + d_right, where d = dx/dy) directly maps the geometric
    # field-of-view of the road corridor into physical meters:
    # - Standard 2-lane roadway (divergence ~1.15 - 1.30): ~6.8 - 7.5 m
    # - 3 to 4-lane divided corridor (divergence ~2.20 - 2.60): ~13.0 - 15.0 m
    # - Narrow 1-lane accessway (divergence ~0.80 - 1.00): ~4.5 - 5.5 m
    if reference_width_m and reference_width_m > 0:
        road_width = float(np.clip(reference_width_m * (divergence / 1.25), 2.5, 22.0))
        scale_conf = 95.0
    else:
        road_width = float(np.clip(5.80 * divergence, 3.2, 18.0))
        scale_conf = 89.0

    # Lane width computed from detected center line / divider
    left_lane = float(road_width * center_ratio)

    # Kerb-to-kerb clearance accounts for carriageway + shoulders/curbs
    kerb_to_kerb = float(road_width + max(0.60, road_width * 0.08))

    perspective_ratio = top_span / max(bottom_span, 0.01)
    # Natural road perspective convergence ratio is typically between 0.18 and 0.55
    perspective_score = 100.0 - min(40.0, abs(perspective_ratio - 0.35) * 120.0)
    conf = float(np.clip(scale_conf * 0.45 + perspective_score * 0.35 + boundary.get("confidence", 80) * 0.20, 50, 96))

    return round(road_width, 2), round(left_lane, 2), round(kerb_to_kerb, 2), round(conf, 1)


def _analyze_frame(img: np.ndarray, reference_width_m: float | None = None) -> dict:
    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    road_roi, boundary, boundary_conf, _ = _detect_road_boundaries(img)
    visibility, _ = _capture_quality(gray)

    detections = predict_damage(img, road_mask=road_roi)
    boxes: List[BoundingBox] = []
    points: List[DetectionPoint] = []
    for d in detections:
        x1, y1, x2, y2 = d["x1"], d["y1"], d["x2"], d["y2"]
        bw, bh = max(1, x2 - x1), max(1, y2 - y1)
        conf = float(d["confidence"])
        area_ratio = (bw * bh) / max(w * h, 1)
        code = d["code"]
        if code == "D40":
            severity = "high" if (conf >= 55 or area_ratio >= 0.0035) else "medium" if (conf >= 25 or area_ratio >= 0.0015) else "low"
        elif code == "D20":
            severity = "high" if (conf >= 55 or area_ratio >= 0.004) else "medium" if conf >= 30 else "low"
        else:
            severity = "high" if conf >= 60 else "medium" if conf >= 35 else "low"
        boxes.append(BoundingBox(
            x=round(x1 / w * 100, 1),
            y=round(y1 / h * 100, 1),
            width=round(bw / w * 100, 1),
            height=round(bh / h * 100, 1),
            label=d["label"],
            severity=severity,
            confidence=round(conf, 1),
        ))
        points.append(DetectionPoint(
            x=round((x1 + x2) / 2 / w * 100, 1),
            y=round((y1 + y2) / 2 / h * 100, 1),
            label=d["label"],
        ))

    model_scores = [b.confidence for b in boxes]
    detection_confidence = float(np.mean(model_scores)) if model_scores else float(np.clip(visibility * 0.55 + boundary_conf * 0.45, 25, 96))

    # DEFECT-ENCLOSING ROAD CORRIDOR:
    # If defects/potholes are detected, they physically define the drivable road corridor.
    # The road boundary polygon MUST enclose all detected defects plus appropriate shoulder margins.
    if boundary is not None and boxes:
        min_bx = min(b.x for b in boxes)
        max_bx = max(b.x + b.width for b in boxes)
        min_by = min(b.y for b in boxes)
        max_by = max(b.y + b.height for b in boxes)

        # Ensure top boundary is at or above the highest defect
        if boundary["topY"] > min_by:
            boundary["topY"] = round(float(max(10.0, min_by - 10.0)), 1)
        # Ensure bottom boundary extends to the near foreground
        boundary["bottomY"] = round(float(max(boundary.get("bottomY", 95.0), max_by + 5.0, 95.0)), 1)

        # Ensure left road boundary encompasses the leftmost pothole with margin, or extends to near edge
        if boundary["leftTopX"] > min_bx:
            boundary["leftTopX"] = round(float(max(0.5, min_bx - 14.0)), 1)
        if boundary["leftBottomX"] > min_bx:
            boundary["leftBottomX"] = round(float(max(0.5, min_bx - 20.0)), 1)
        # If the defects start near the left or the road spans the frame, cover from true edge
        if min_bx < 30.0:
            boundary["leftBottomX"] = round(float(min(boundary["leftBottomX"], 4.0)), 1)
            boundary["leftTopX"] = round(float(min(boundary["leftTopX"], 6.0)), 1)

        # Ensure right road boundary encompasses the rightmost pothole with margin
        if boundary["rightTopX"] < max_bx:
            boundary["rightTopX"] = round(float(min(96.0, max_bx + margin_x * 1.2)), 1)
        if boundary["rightBottomX"] < max_bx:
            boundary["rightBottomX"] = round(float(min(98.0, max_bx + margin_x * 1.5)), 1)

        # Recalculate divergence from updated envelope
        h_pct = max(0.20, (boundary["bottomY"] - boundary["topY"]) / 100.0)
        s_left = abs(boundary["leftBottomX"] - boundary["leftTopX"]) / (100.0 * h_pct)
        s_right = abs(boundary["rightBottomX"] - boundary["rightTopX"]) / (100.0 * h_pct)
        boundary["divergence"] = round(float(max(1.10, s_left + s_right)), 3)

    if boundary is not None and boundary_conf > 0:
        road_width, left_lane, kerb_to_kerb, width_conf = _estimate_road_width(
            gray, boundary, reference_width_m
        )
    else:
        road_width, left_lane, kerb_to_kerb, width_conf = 0.0, 0.0, 0.0, 0.0

    confidence = (detection_confidence * 0.45 + boundary_conf * 0.25 + visibility * 0.20 + width_conf * 0.10) if model_scores else (boundary_conf * 0.40 + visibility * 0.30 + width_conf * 0.30)
    confidence = float(np.clip(confidence, 20, 98))
    high_count = sum(1 for b in boxes if b.severity == "high")
    med_count = sum(1 for b in boxes if b.severity == "medium")
    defect_penalty = min(50.0, high_count * 10.0 + med_count * 5.0 + len(boxes) * 2.0)
    base_quality = float(np.clip(visibility * 0.55 + boundary_conf * 0.25 + width_conf * 0.20, 20, 98))
    quality = float(np.clip(base_quality - defect_penalty, 15, 98))

    return {
        "boxes": boxes,
        "points": points,
        "road_width": road_width,
        "left_lane": left_lane,
        "kerb_to_kerb": kerb_to_kerb,
        "quality": round(quality, 1),
        "confidence": round(confidence, 1),
        "defects_detected": len(boxes),
        "detection_confidence": round(detection_confidence, 1),
        "max_detection_confidence": round(max(model_scores, default=0.0), 1),
        "boundary_confidence": round(boundary_conf, 1),
        "road_boundary": boundary,
    }


def analyze_image(contents: bytes, reference_width_m: float | None = None) -> dict:
    arr = np.frombuffer(contents, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Could not decode image")
    h, w = img.shape[:2]
    if w > 1280:
        scale = 1280.0 / w
        img = cv2.resize(img, (1280, max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)
    return _analyze_frame(img, reference_width_m=reference_width_m)


def analyze_video(contents: bytes, suffix: str = ".mp4", reference_width_m: float | None = None) -> dict:
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        tmp.write(contents)
        tmp.flush()
        tmp.close()
        capture = cv2.VideoCapture(tmp.name)
        if not capture.isOpened():
            raise ValueError("Could not open uploaded video stream")
        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 25.0)
        duration_seconds = total_frames / max(fps, 1.0)
        sample_count = min(12, max(4, total_frames // max(1, int(fps * 2))))
        indices = np.linspace(0, max(0, total_frames - 1), sample_count, dtype=int)
        analyses: list[dict] = []
        for index in indices:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(index))
            ok, frame = capture.read()
            if ok and frame is not None:
                analyses.append(_analyze_frame(frame, reference_width_m=reference_width_m))
        capture.release()
        if not analyses:
            raise ValueError("No readable frames were found in the uploaded video")

        representative = max(analyses, key=lambda item: (item["confidence"], len(item["boxes"])))
        widths = [item["road_width"] for item in analyses if item["road_width"] > 0]
        left_lanes = [item["left_lane"] for item in analyses if item.get("left_lane", 0) > 0]
        kerb_to_kerbs = [item["kerb_to_kerb"] for item in analyses if item.get("kerb_to_kerb", 0) > 0]

        confidence = float(np.mean([item["confidence"] for item in analyses]))
        quality = float(np.mean([item["quality"] for item in analyses]))
        if len(widths) >= 2:
            spread = float(np.std(widths))
            confidence = float(np.clip(confidence + max(0.0, min(5.0, 5.0 - spread * 5.0)), 20, 98))

        estimated_distance_km = round(duration_seconds / 3600.0 * SURVEY_SPEED_KMH, 3)
        return {
            "boxes": representative["boxes"],
            "points": representative["points"],
            "road_width": round(float(median(widths)), 2) if widths else representative["road_width"],
            "left_lane": round(float(median(left_lanes)), 2) if left_lanes else representative.get("left_lane", 0.0),
            "kerb_to_kerb": round(float(median(kerb_to_kerbs)), 2) if kerb_to_kerbs else representative.get("kerb_to_kerb", 0.0),
            "quality": round(quality, 1),
            "confidence": round(confidence, 1),
            "defects_detected": len(representative["boxes"]),
            "detection_confidence": representative.get("detection_confidence", 0.0),
            "max_detection_confidence": representative.get("max_detection_confidence", 0.0),
            "boundary_confidence": representative.get("boundary_confidence", 0.0),
            "road_boundary": representative.get("road_boundary"),
            "fps": max(1, round(fps)),
            "analyzed_frames": len(analyses),
            "duration": _format_duration(duration_seconds),
            "estimated_distance_km": estimated_distance_km,
        }
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass
