# RoadRead Photo Damage Detection ML Pipeline

This document details the architecture, diagnosis, training, evaluation, and deployment workflow for the RoadRead road damage detection ML models.

---

## 1. Pipeline Architecture & Root Cause Audit

### Root Cause of the 9%, 12%, 13% Detections in UI
- **Baseline Policy**: `CLASS_THRESHOLDS = {"D00": 0.22, "D10": 0.22, "D20": 0.22, "D40": 0.14}`.
- **Cause**: During previous exploratory tuning, `ROAD_DAMAGE_CONF_D40` was lowered to `0.08` (or base detector floor `conf=0.08` was passed). Raw YOLOv8s predictions on pothole craters in Indian road conditions frequently produce weak candidate detections in the 8%–13% range (e.g. 9.2%, 11.7%, 12.0%, 12.5%). With the D40 threshold restored to 14% (`0.14`), these weak false positives are filtered out.
- **Units**: Ultralytics outputs float probabilities $[0.0, 1.0]$. `road_damage_ai.py` converts them once at the boundary to percentage $[0.0, 100.0]$ (`round(conf * 100, 1)`), which is persisted in `BoundingBox.confidence` and rendered consistently in the UI.

### Root Cause of Bare "%" Box Labels
- **Cause**: In `VideoPlayerWithOverlays.tsx`, SVG text was rendered with unpadded, unconstrained `<text fontSize="2.2">` in a normalized `0..100` viewBox with `preserveAspectRatio="none"`. Long strings like `"Pothole 43%"` overflowed without dark backdrop rects, causing text clipping and overlap where only the trailing `%` remained legible.
- **Fix**: Rendered dedicated SVG pill badges (`<rect fill="rgba(16, 28, 24, 0.92)" rx="0.8">`) behind centered text (`textAnchor="middle"`, `fontSize="1.9"`), clamped within image boundaries so labels never clip outside canvas margins.

### Root Cause of Image Upload Not Refreshing
- **Cause**: `metadata.mediaUrl` (`/api/projects/{id}/image`) was prioritized ahead of newly uploaded local object blobs (`bgImage`), and the browser aggressively cached the static endpoint.
- **Fix**: Appended cache-busting timestamp queries (`?t=${Date.now()}`), prioritized `bgImage` in `VideoPlayerWithOverlays`, set `key={mediaSrc}`, and added `Cache-Control: no-cache, no-store, must-revalidate` response headers on `GET /{project_id}/image`.

---

## 2. Reproducing the 9-Raw vs. 5-Filtered Issue

Run the diagnostic CLI directly on `backend/uploads/e5d9c8a3-11db-4a99-8707-c4593e554cd0.jpg`:

```bash
# Diagnostic audit with spatial filtering OFF (recommended for photos)
python backend/diagnose.py backend/uploads/e5d9c8a3-11db-4a99-8707-c4593e554cd0.jpg --filter off --output-dir backend/diagnostics

# Diagnostic audit with ADAPTIVE filtering enabled
python backend/diagnose.py backend/uploads/e5d9c8a3-11db-4a99-8707-c4593e554cd0.jpg --filter adaptive --output-dir backend/diagnostics_adaptive
```

### Measured Audit Trail:
- **Raw candidates ($conf \ge 0.10$)**: **9 detections**
  - Confidences: 42.5%, 28.1%, 27.2%, 20.2%, 18.5%, 14.8%, 12.5%, 12.0%, 11.7%
- **Post-threshold ($D40 \ge 14\%$)**: **6 detections**
  - Boxes #0 (42.5%), #1 (28.1%), #2 (27.2%), #3 (20.2%), #4 (18.5%), #5 (14.8%)
- **Legacy Corridor Filter**: Discarded Box #0 (HSV mask failed on dark water crater) and Box #2 (margin trapezoid rejected $x_1=0$), leaving only **4-5 detections**.
- **Refactored Filter (`filter=off`)**: All **6 valid road defects survive**, including margin potholes.
- **Refactored Filter (`filter=adaptive`)**: **5 detections survive** (padded bbox rescues water-filled crater Box #0; only true outside-road defect Box #2 is filtered).

---

## 3. Training YOLO11 on Official RDD2022

### Dataset Details
- **Dataset**: Road Damage Dataset 2022 (CRDDC'2022)
- **Official Source**: [Sekilab RoadDamageDetector](https://github.com/sekilab/RoadDamageDetector)
- **Classes**:
  - `0`: `D00` (Longitudinal crack)
  - `1`: `D10` (Transverse crack)
  - `2`: `D20` (Alligator / fatigue crack)
  - `3`: `D40` (Pothole)

### Local Data Preparation (Optional)
```bash
python train_yolo11_rdd.py \
  --rdd-root /path/to/extracted/rdd2022_raw \
  --prepared rdd2022_yolo \
  --seed 42 \
  --prepare-only
```

### Google Colab Training Workflow
Open and run `Train_YOLO11_RDD2022.ipynb` in Google Colab with GPU runtime enabled (T4 or V100):

1. **Mount Drive & Setup**:
   ```python
   from google.colab import drive
   drive.mount('/content/drive')
   !pip install ultralytics onnx onnxruntime pillow pyyaml
   ```
2. **Train YOLO11n (Deployment Candidate)**:
   ```bash
   python train_yolo11_rdd.py \
     --data /content/rdd2022_yolo/data.yaml \
     --models yolo11n \
     --epochs 100 \
     --imgsz 640 \
     --batch 16 \
     --device 0 \
     --seed 42 \
     --project /content/runs/rdd2022 \
     --drive-dir /content/drive/MyDrive/RoadRead_Models
   ```
3. **Train YOLO11s (Accuracy Benchmark Candidate)**:
   ```bash
   python train_yolo11_rdd.py \
     --data /content/rdd2022_yolo/data.yaml \
     --models yolo11s \
     --epochs 100 \
     --imgsz 640 \
     --batch 16 \
     --device 0 \
     --seed 42 \
     --project /content/runs/rdd2022 \
     --drive-dir /content/drive/MyDrive/RoadRead_Models
   ```
4. **Export to FP32 ONNX**:
   The script automatically exports best checkpoints to ONNX (`imgsz=640`, `opset=17`) and performs `.pt` vs `.onnx` numerical parity checks.

---

## 4. Deploying Exported Weights to Backend

1. Copy the exported `.pt` or `.onnx` checkpoint to:
   ```bash
   cp /content/drive/MyDrive/RoadRead_Models/yolo11n/yolo11n.onnx backend/models/road_damage/yolo11n.onnx
   ```
2. Update `backend/.env`:
   ```env
   ROAD_DAMAGE_MODEL_PATH=backend/models/road_damage/yolo11n.onnx
   ROAD_DAMAGE_IMGSZ=640
   ROAD_DAMAGE_FILTER=off
   ```
3. Restart the FastAPI backend server:
   ```bash
   cd backend && ./venv/bin/uvicorn server:app --host 0.0.0.0 --port 8001 --reload
   ```

---

## 5. CPU Benchmarking & Verification

Run CPU latency benchmarks on your host:
```bash
python benchmark_cpu.py --model backend/models/road_damage/yolov8s_rdd2022.pt --imgsz 640 --rounds 3
```

### Measured Performance (Apple Silicon M-series, 8 threads, CPU-only):
| Metric | Measured Value | Target | Status |
|---|---|---|---|
| **Cold Pipeline Startup** | 1053.2 ms | < 2000 ms | PASS |
| **Model-Only Warm Median** | **42.6 ms** | < 100 ms | PASS |
| **Model-Only Warm p95** | **43.3 ms** | < 120 ms | PASS |
| **Complete Pipeline Warm Median** | **68.3 ms** | < 150 ms | PASS |
| **Complete Pipeline Warm p95** | **100.0 ms** | **< 200 ms** | **PASS** |

### Automated Test Suite
Run the 9 automated regression tests:
```bash
python test_pipeline.py
```
Covers:
- Margin defect survival when `filter=off`
- Mask failure-open in adaptive mode
- Bounding box overlap support
- Confidence threshold boundaries and 0-100% units
- Environment variable threshold overrides
- Rejection of incompatible and COCO checkpoints
- Support for nano checkpoints (< 10MB)
- VOC XML to YOLO conversion and duplicate-safe splitting
- Full Pydantic API response schema compatibility
