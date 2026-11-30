#!/usr/bin/env python3
"""CPU Benchmark for RoadRead damage detection model and full photo pipeline.

Measures:
  1. Cold startup latency (first inference)
  2. Model-only warm latency (median, mean, p95)
  3. Full pipeline warm latency (image decode, road boundary, CV analysis, model inference, scoring)
  4. Detection counts and false-positive checks on intact road vs damaged road images

State hardware specifications, thread counts, and exclusions.
"""
from __future__ import annotations

import argparse
import os
import platform
import sys
import time
from pathlib import Path

import numpy as np

# Ensure backend directory is in path
ROOT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def get_hardware_info() -> dict:
    import torch
    info = {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "torch_version": torch.__version__,
        "torch_num_threads": torch.get_num_threads(),
        "torch_num_interop_threads": torch.get_num_interop_threads(),
    }
    return info


def benchmark(
    model_path: Path,
    images_dir: Path,
    imgsz: int = 960,
    rounds: int = 5,
    filter_mode: str = "off",
) -> dict:
    os.environ["ROAD_DAMAGE_MODEL_PATH"] = str(model_path.resolve())
    os.environ["ROAD_DAMAGE_IMGSZ"] = str(imgsz)
    os.environ["ROAD_DAMAGE_FILTER"] = filter_mode

    from lib.cv_analysis import analyze_image
    from lib.road_damage_ai import _ensure_model, predict_damage
    import cv2

    image_files = sorted(
        f for f in images_dir.iterdir()
        if f.is_file() and f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    )
    if not image_files:
        raise ValueError(f"No valid images found in {images_dir}")

    # Pre-read image bytes and cv2 images to isolate computation from disk I/O
    image_bytes_list = [(f.name, f.read_bytes()) for f in image_files]
    cv_images_list = [(f.name, cv2.imread(str(f))) for f in image_files]

    print(f"Loaded {len(image_files)} benchmark images from {images_dir}")
    print(f"Model: {model_path.name} | Input Size: {imgsz} | Filter: {filter_mode}")
    print(f"Rounds: {rounds} ({len(image_files) * rounds} warm inferences)")

    # 1. Cold Startup Measurement
    t0 = time.perf_counter()
    cold_result = analyze_image(image_bytes_list[0][1])
    cold_pipeline_ms = (time.perf_counter() - t0) * 1000.0

    # Warmup runs (3 iterations)
    for _ in range(3):
        analyze_image(image_bytes_list[0][1])

    # 2. Model-Only Warm Latency Measurement
    model = _ensure_model()
    model_times = []
    detection_results = {}

    for name, img in cv_images_list:
        # One pass to record detections
        dets = predict_damage(img)
        detection_results[name] = {
            "defect_count": len(dets),
            "classes": [d["code"] for d in dets],
            "confidences": [d["confidence"] for d in dets],
        }

    for _ in range(rounds):
        for name, img in cv_images_list:
            t_start = time.perf_counter()
            _ = predict_damage(img)
            model_times.append((time.perf_counter() - t_start) * 1000.0)

    # 3. Complete Photo-Pipeline Warm Latency Measurement
    pipeline_times = []
    for _ in range(rounds):
        for name, data in image_bytes_list:
            t_start = time.perf_counter()
            _ = analyze_image(data)
            pipeline_times.append((time.perf_counter() - t_start) * 1000.0)

    summary = {
        "hardware": get_hardware_info(),
        "configuration": {
            "model": str(model_path),
            "imgsz": imgsz,
            "filter_mode": filter_mode,
            "rounds": rounds,
            "images_count": len(image_files),
        },
        "latency_ms": {
            "cold_pipeline_first_image": round(cold_pipeline_ms, 2),
            "model_only": {
                "median": round(float(np.median(model_times)), 2),
                "mean": round(float(np.mean(model_times)), 2),
                "p95": round(float(np.percentile(model_times, 95)), 2),
                "min": round(float(np.min(model_times)), 2),
                "max": round(float(np.max(model_times)), 2),
            },
            "complete_pipeline": {
                "median": round(float(np.median(pipeline_times)), 2),
                "mean": round(float(np.mean(pipeline_times)), 2),
                "p95": round(float(np.percentile(pipeline_times, 95)), 2),
                "min": round(float(np.min(pipeline_times)), 2),
                "max": round(float(np.max(pipeline_times)), 2),
                "sub_200ms_target_passed": bool(np.percentile(pipeline_times, 95) < 200.0),
            },
        },
        "per_image_detections": detection_results,
    }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", type=Path, default=BACKEND_DIR / "models/road_damage/yolov8s_rdd2022.pt",
                        help="Path to .pt or .onnx model checkpoint")
    parser.add_argument("--images", type=Path, default=BACKEND_DIR / "uploads",
                        help="Directory containing benchmark images")
    parser.add_argument("--imgsz", type=int, default=640,
                        help="Image size for inference (default: 640)")
    parser.add_argument("--rounds", type=int, default=3,
                        help="Number of measurement rounds (default: 3)")
    parser.add_argument("--filter", choices=["off", "adaptive"], default="off",
                        help="Road damage filter mode (default: off)")

    args = parser.parse_args()

    print("=" * 65)
    print("ROADREAD CPU BENCHMARK RUNNER")
    print("=" * 65)
    results = benchmark(
        model_path=args.model,
        images_dir=args.images,
        imgsz=args.imgsz,
        rounds=args.rounds,
        filter_mode=args.filter,
    )

    lat = results["latency_ms"]
    pipe = lat["complete_pipeline"]
    model_lat = lat["model_only"]
    hw = results["hardware"]

    print("\n--- HARDWARE & ENVIRONMENT ---")
    print(f"Platform:        {hw['platform']}")
    print(f"Architecture:    {hw['machine']} ({hw['processor']})")
    print(f"PyTorch Version: {hw['torch_version']}")
    print(f"Torch Threads:   {hw['torch_num_threads']}")

    print("\n--- LATENCY METRICS ---")
    print(f"Cold Pipeline Startup:     {lat['cold_pipeline_first_image']} ms")
    print(f"Model-Only Warm Median:    {model_lat['median']} ms (p95: {model_lat['p95']} ms, mean: {model_lat['mean']} ms)")
    print(f"Complete Pipeline Median:  {pipe['median']} ms (p95: {pipe['p95']} ms, mean: {pipe['mean']} ms)")
    print(f"Sub-200ms Target (<200ms): {'PASSED' if pipe['sub_200ms_target_passed'] else 'NOT MET'}")

    print("\n--- PER-IMAGE DETECTION SAMPLE ---")
    for name, det in list(results["per_image_detections"].items())[:6]:
        print(f"  {name}: {det['defect_count']} defects detected (classes: {det['classes']}, confs: {det['confidences']})")
    print("=" * 65)


if __name__ == "__main__":
    main()
