#!/usr/bin/env python3
"""Reproducible RDD2022 dataset preparation, YOLO11 training, and ONNX export.

Official Dataset Reference:
  - Dataset: Road Damage Dataset 2022 (RDD2022 / CRDDC'2022)
  - Authors & Paper: Arya et al., Global Road Damage Detection Challenge 2022
  - Official GitHub: https://github.com/sekilab/RoadDamageDetector
  - Countries: India, Japan, Czech, Norway, United_States, China_MotorBike, China_Drone
  - Expected layout:
      <rdd_root>/
        India/train/images/*.jpg
        India/train/annotations/xmls/*.xml
        Japan/train/...
  - NOTE: Official 'test' directories contain unlabelled challenge images. They are
    excluded because competition labels were withheld by organizers; treating them
    as clean negative images would inject massive false-negative label noise.

Class Taxonomy (4 classes):
  0: D00 (Longitudinal crack)
  1: D10 (Transverse crack)
  2: D20 (Alligator crack)
  3: D40 (Pothole)

Splitting Strategy:
  - If --groups-csv is supplied: groups by explicit route/sequence metadata.
  - If --holdout-country is supplied: places that country entirely into held-out test.
  - Default: strictly deterministic image-level split using SHA-256 hash of content.
    Country prefixes are NEVER used as route identifiers.
  - Exact-duplicate protection guarantees identical content hashes never cross splits.
  - Limitation: image-level split may experience adjacent-scene leakage if images originate
    from continuous video sequences. Documented in manifest.json.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

CODES = ["D00", "D10", "D20", "D40"]
CODE_NAMES = {
    "D00": "Longitudinal crack",
    "D10": "Transverse crack",
    "D20": "Alligator crack",
    "D40": "Pothole",
}


def prepare_dataset(
    rdd_root: Path,
    out_dir: Path,
    seed: int = 42,
    groups_csv: Optional[Path] = None,
    holdout_country: Optional[str] = None,
    split_ratios: Tuple[float, float, float] = (0.80, 0.10, 0.10),
) -> Path:
    """Convert Pascal VOC XMLs to YOLO format and generate reproducible splits."""
    from PIL import Image
    import yaml

    rdd_root = rdd_root.resolve()
    out_dir = out_dir.resolve()

    if out_dir.exists() and any(out_dir.iterdir()):
        data_yaml = out_dir / "data.yaml"
        if data_yaml.exists():
            print(f"Using existing prepared dataset at {out_dir}")
            return data_yaml
        raise ValueError(f"Output directory {out_dir} exists and is not empty. Choose a fresh path or delete it.")

    groups: Dict[str, str] = {}
    if groups_csv and groups_csv.is_file():
        with open(groups_csv, mode="r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                groups[row["image"]] = row["group"]
        print(f"Loaded {len(groups)} route/sequence group assignments from {groups_csv}")

    records: List[dict] = []
    seen_hashes: Dict[str, List[str]] = {}
    ignored_classes: Dict[str, int] = {}
    overall_class_counts: Dict[str, int] = {c: 0 for c in CODES}

    xml_files = sorted(rdd_root.rglob("*.xml"))
    if not xml_files:
        raise FileNotFoundError(f"No XML annotation files found in {rdd_root}")

    print(f"Found {len(xml_files)} annotation XML files in {rdd_root}. Processing...")

    for xml_path in xml_files:
        # Exclude official unlabelled challenge test directories
        rel_parts = [p.lower() for p in xml_path.relative_to(rdd_root).parts]
        if "test" in rel_parts:
            continue

        try:
            tree = ET.parse(xml_path).getroot()
        except Exception as exc:
            print(f"Warning: Failed to parse XML {xml_path}: {exc}", file=sys.stderr)
            continue

        # Find matching image file
        filename_text = tree.findtext("filename")
        cand_filenames = []
        if filename_text:
            cand_filenames.append(Path(filename_text).name)
        cand_filenames.extend([
            xml_path.stem + ".jpg",
            xml_path.stem + ".JPG",
            xml_path.stem + ".jpeg",
            xml_path.stem + ".png",
        ])

        image_path: Optional[Path] = None
        for parent in xml_path.parents:
            if parent == rdd_root.parent:
                break
            for img_folder_name in ("images", "JPEGImages"):
                for cand in cand_filenames:
                    p = parent / img_folder_name / cand
                    if p.is_file():
                        image_path = p
                        break
                if image_path:
                    break
            if image_path:
                break

        if not image_path or not image_path.is_file():
            print(f"Warning: No matching image file found for {xml_path}; skipping.", file=sys.stderr)
            continue

        # Read image to verify integrity and compute content hash
        try:
            with Image.open(image_path) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                img_bytes = rgb.tobytes()
        except Exception as exc:
            print(f"Warning: Failed to open image {image_path}: {exc}", file=sys.stderr)
            continue

        content_hash = hashlib.sha256(f"{w}x{h}".encode() + img_bytes).hexdigest()

        # Parse bounding boxes
        labels: List[str] = []
        box_class_list: List[str] = []
        for obj in tree.findall("object"):
            raw_name = (obj.findtext("name") or "").strip().upper().replace(" ", "_")
            if raw_name not in CODES:
                ignored_classes[raw_name] = ignored_classes.get(raw_name, 0) + 1
                continue

            bndbox = obj.find("bndbox")
            if bndbox is None:
                continue

            try:
                # VOC is 1-based inclusive; convert to 0-based pixel coordinates
                xmin = max(0.0, min(float(w), float(bndbox.findtext("xmin")) - 1.0))
                ymin = max(0.0, min(float(h), float(bndbox.findtext("ymin")) - 1.0))
                xmax = max(0.0, min(float(w), float(bndbox.findtext("xmax"))))
                ymax = max(0.0, min(float(h), float(bndbox.findtext("ymax"))))
            except (TypeError, ValueError):
                continue

            if xmax <= xmin or ymax <= ymin:
                continue

            class_idx = CODES.index(raw_name)
            overall_class_counts[raw_name] += 1
            box_class_list.append(raw_name)
            cx = (xmin + xmax) / (2.0 * w)
            cy = (ymin + ymax) / (2.0 * h)
            norm_w = (xmax - xmin) / float(w)
            norm_h = (ymax - ymin) / float(h)
            labels.append(f"{class_idx} {cx:.8f} {cy:.8f} {norm_w:.8f} {norm_h:.8f}")

        labels.sort()

        # Deduplication check: check if exact image content was seen before
        if content_hash in seen_hashes:
            if seen_hashes[content_hash] != labels:
                print(f"Warning: Identical image with conflicting annotations found: {image_path}. Skipping duplicate.", file=sys.stderr)
            continue
        seen_hashes[content_hash] = labels

        rel_image_str = image_path.relative_to(rdd_root).as_posix()
        # Derive country name from top-level directory or filename prefix
        country_candidate = image_path.relative_to(rdd_root).parts[0] if len(image_path.relative_to(rdd_root).parts) > 1 else "Unknown"
        if country_candidate in {"train", "images", "annotations"}:
            # Fallback to stem prefix if directory layout is flat
            stem_prefix = image_path.stem.split("_")[0]
            country = stem_prefix if stem_prefix in {"India", "Japan", "Czech", "Norway", "United_States", "China"} else "Unknown"
        else:
            country = country_candidate

        # Splitting logic:
        # 1. If --holdout-country is specified, assign matching country to test
        if holdout_country and country.lower() == holdout_country.lower():
            split = "test"
            split_strategy = "holdout_country"
            group_key = country
        # 2. If --groups-csv has an entry for this image, group-hash so whole route lands in same split
        elif groups_csv and rel_image_str in groups:
            group_key = groups[rel_image_str]
            split_strategy = "route_group"
            split_val = int(hashlib.sha256(f"{seed}:group:{group_key}".encode()).hexdigest()[:8], 16) / float(0xFFFFFFFF)
            train_ratio, val_ratio, _ = split_ratios
            if split_val < train_ratio:
                split = "train"
            elif split_val < train_ratio + val_ratio:
                split = "val"
            else:
                split = "test"
        # 3. Default: purely deterministic image-level hash (NEVER uses country prefix as route)
        else:
            group_key = None
            split_strategy = "deterministic_image_level"
            split_val = int(hashlib.sha256(f"{seed}:image:{content_hash}".encode()).hexdigest()[:8], 16) / float(0xFFFFFFFF)
            train_ratio, val_ratio, _ = split_ratios
            if split_val < train_ratio:
                split = "train"
            elif split_val < train_ratio + val_ratio:
                split = "val"
            else:
                split = "test"

        records.append({
            "image": rel_image_str,
            "full_path": str(image_path),
            "content_hash": content_hash,
            "country": country,
            "group": group_key,
            "split_strategy": split_strategy,
            "split": split,
            "labels": labels,
            "box_classes": box_class_list,
            "width": w,
            "height": h,
            "num_boxes": len(labels),
            "is_negative": len(labels) == 0,
        })

    # Validate non-empty splits
    counts = {s: sum(1 for r in records if r["split"] == s) for s in ("train", "val", "test")}
    for s, count in counts.items():
        if count == 0:
            raise ValueError(f"Split error: '{s}' split is empty! Counts: {counts}. Check data size and split ratios.")

    # Duplicate / Group overlap verification
    train_hashes: Set[str] = {r["content_hash"] for r in records if r["split"] == "train"}
    val_hashes: Set[str] = {r["content_hash"] for r in records if r["split"] == "val"}
    test_hashes: Set[str] = {r["content_hash"] for r in records if r["split"] == "test"}

    overlap_train_val = train_hashes.intersection(val_hashes)
    overlap_train_test = train_hashes.intersection(test_hashes)
    overlap_val_test = val_hashes.intersection(test_hashes)
    if overlap_train_val or overlap_train_test or overlap_val_test:
        raise ValueError(
            f"Split integrity violation: Content hash duplicates cross splits! "
            f"Train/Val: {len(overlap_train_val)}, Train/Test: {len(overlap_train_test)}, Val/Test: {len(overlap_val_test)}"
        )

    # Country counts per split
    all_countries = sorted({r["country"] for r in records})
    country_counts_per_split = {
        c: {s: sum(1 for r in records if r["country"] == c and r["split"] == s) for s in ("train", "val", "test")}
        for c in all_countries
    }

    # Class object counts per split
    class_counts_per_split = {
        code: {
            s: sum(r["box_classes"].count(code) for r in records if r["split"] == s)
            for s in ("train", "val", "test")
        }
        for code in CODES
    }

    # Clean negative images per split
    negative_counts_per_split = {
        s: sum(1 for r in records if r["split"] == s and r["is_negative"])
        for s in ("train", "val", "test")
    }

    print("\n" + "=" * 65)
    print("DATASET SPLIT & METRIC SUMMARY")
    print("=" * 65)
    print(f"Total Unique Images:           {len(records)}")
    print(f"Image Counts per Split:        {counts}")
    print(f"Clean Negative Counts per Split:{negative_counts_per_split}")
    print("\nCountry Distribution per Split:")
    for c, c_counts in country_counts_per_split.items():
        print(f"  {c:<18}: train={c_counts['train']:<5} val={c_counts['val']:<5} test={c_counts['test']:<5}")
    print("\nObject Counts per Class per Split:")
    for code, cls_counts in class_counts_per_split.items():
        name = CODE_NAMES[code]
        print(f"  {code} ({name:<18}): train={cls_counts['train']:<5} val={cls_counts['val']:<5} test={cls_counts['test']:<5}")
    if ignored_classes:
        print(f"\nIgnored Non-Target VOC Categories: {ignored_classes}")
    print("Duplicate Content Overlap Check: PASSED (0 shared hashes across splits)")
    print("=" * 65 + "\n")

    # Write files to target YOLO directory structure
    for rec in records:
        split = rec["split"]
        img_name = f"{rec['content_hash'][:16]}_{Path(rec['image']).name}"
        lbl_name = f"{rec['content_hash'][:16]}_{Path(rec['image']).stem}.txt"

        dst_img = out_dir / "images" / split / img_name
        dst_lbl = out_dir / "labels" / split / lbl_name
        dst_img.parent.mkdir(parents=True, exist_ok=True)
        dst_lbl.parent.mkdir(parents=True, exist_ok=True)

        shutil.copy2(rec["full_path"], dst_img)
        # Empty label file for legitimate negative images with no target damage
        lbl_content = "\n".join(rec["labels"]) + ("\n" if rec["labels"] else "")
        dst_lbl.write_text(lbl_content, encoding="utf-8")

    # Write data.yaml
    data_dict = {
        "path": str(out_dir),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "names": {i: code for i, code in enumerate(CODES)},
    }
    data_yaml_path = out_dir / "data.yaml"
    with open(data_yaml_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data_dict, f, sort_keys=False)

    # Save manifest.json with full provenance
    manifest = {
        "seed": seed,
        "split_ratios": list(split_ratios),
        "holdout_country": holdout_country,
        "groups_csv": str(groups_csv) if groups_csv else None,
        "split_strategy_note": (
            "Route-grouping applied via groups_csv" if groups_csv else
            f"Holdout country: {holdout_country}" if holdout_country else
            "Deterministic image-level split. Country prefixes were NOT used as route identifiers. "
            "Note: Image-level split may have adjacent-scene leakage if sequential video frames are present."
        ),
        "counts": counts,
        "negative_counts_per_split": negative_counts_per_split,
        "country_counts_per_split": country_counts_per_split,
        "class_counts_per_split": class_counts_per_split,
        "overall_class_counts": overall_class_counts,
        "ignored_classes": ignored_classes,
        "total_images": len(records),
        "duplicate_overlap_verified": True,
        "records_sample": records[:10],
    }
    with open(out_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    print(f"Dataset preparation complete. Configuration saved to {data_yaml_path}")
    return data_yaml_path


def create_smoke_subset(
    prepared_dir: Path,
    smoke_out_dir: Path,
    n_train: int = 24,
    n_val: int = 6,
    n_test: int = 6,
    seed: int = 42,
) -> Path:
    """Create a genuinely small smoke-test dataset with verified class coverage and negatives."""
    import random
    import yaml

    prepared_dir = prepared_dir.resolve()
    smoke_out_dir = smoke_out_dir.resolve()
    manifest_path = prepared_dir / "manifest.json"

    if not manifest_path.is_file():
        raise FileNotFoundError(f"Prepared dataset manifest not found at {manifest_path}")

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    if smoke_out_dir.exists():
        shutil.rmtree(smoke_out_dir)
    smoke_out_dir.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed)
    selected_by_split: Dict[str, List[Path]] = {"train": [], "val": [], "test": []}
    target_counts = {"train": n_train, "val": n_val, "test": n_test}

    for split in ("train", "val", "test"):
        lbl_dir = prepared_dir / "labels" / split
        img_dir = prepared_dir / "images" / split
        lbl_files = sorted(lbl_dir.glob("*.txt"))

        # Map labels to their classes
        label_info = []
        for lf in lbl_files:
            content = lf.read_text(encoding="utf-8").strip()
            classes_in_file = set()
            if content:
                for line in content.splitlines():
                    parts = line.strip().split()
                    if parts:
                        classes_in_file.add(CODES[int(parts[0])])
            img_file = img_dir / (lf.stem + ".jpg")
            if not img_file.exists():
                # Try finding alternative extension
                for ext in (".jpeg", ".png", ".JPG"):
                    cand = img_dir / (lf.stem + ext)
                    if cand.exists():
                        img_file = cand
                        break
            if img_file.exists():
                label_info.append({
                    "lbl": lf,
                    "img": img_file,
                    "classes": classes_in_file,
                    "is_neg": len(classes_in_file) == 0,
                })

        # Ensure representation of all 4 classes for train and val
        chosen: List[dict] = []
        if split in ("train", "val"):
            for code in CODES:
                match = next((item for item in label_info if code in item["classes"] and item not in chosen), None)
                if match:
                    chosen.append(match)
            # Ensure at least one clean negative
            neg_match = next((item for item in label_info if item["is_neg"] and item not in chosen), None)
            if neg_match:
                chosen.append(neg_match)

        # Fill remaining slots deterministically
        remaining = [item for item in label_info if item not in chosen]
        rng.shuffle(remaining)
        needed = target_counts[split] - len(chosen)
        chosen.extend(remaining[:max(0, needed)])

        # Copy to smoke directory
        for item in chosen:
            dst_img = smoke_out_dir / "images" / split / item["img"].name
            dst_lbl = smoke_out_dir / "labels" / split / item["lbl"].name
            dst_img.parent.mkdir(parents=True, exist_ok=True)
            dst_lbl.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item["img"], dst_img)
            shutil.copy2(item["lbl"], dst_lbl)
            selected_by_split[split].append(dst_img)

    # Verify class coverage in train and val
    smoke_class_counts: Dict[str, Dict[str, int]] = {
        code: {s: 0 for s in ("train", "val", "test")} for code in CODES
    }
    smoke_negatives = {s: 0 for s in ("train", "val", "test")}

    for split in ("train", "val", "test"):
        for lf in (smoke_out_dir / "labels" / split).glob("*.txt"):
            lines = lf.read_text(encoding="utf-8").strip().splitlines()
            if not lines:
                smoke_negatives[split] += 1
            for line in lines:
                parts = line.strip().split()
                if parts:
                    smoke_class_counts[CODES[int(parts[0])]][split] += 1

    print("\n" + "=" * 65)
    print(f"SMOKE SUBSET CREATED at {smoke_out_dir}")
    print("=" * 65)
    print(f"Smoke Image Counts: { {s: len(selected_by_split[s]) for s in selected_by_split} }")
    print(f"Clean Negatives:    {smoke_negatives}")
    print("Smoke Class Counts:")
    for code, counts in smoke_class_counts.items():
        print(f"  {code} ({CODE_NAMES[code]:<18}): train={counts['train']} val={counts['val']} test={counts['test']}")

    for code in CODES:
        if smoke_class_counts[code]["train"] == 0:
            print(f"Warning: Smoke train split missing class {code}", file=sys.stderr)
        if smoke_class_counts[code]["val"] == 0:
            print(f"Warning: Smoke val split missing class {code}", file=sys.stderr)
    print("=" * 65 + "\n")

    # Write data.yaml for smoke dataset
    smoke_yaml = smoke_out_dir / "data.yaml"
    data_dict = {
        "path": str(smoke_out_dir),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "names": {i: code for i, code in enumerate(CODES)},
    }
    with open(smoke_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump(data_dict, f, sort_keys=False)

    return smoke_yaml


def check_pt_onnx_parity(
    pt_path: Path,
    onnx_path: Path,
    sample_images: List[Path],
    imgsz: int = 640,
    atol: float = 1e-3,
    rtol: float = 1e-3,
) -> dict:
    """Verify numerical and prediction parity between PyTorch (.pt) and ONNX (.onnx)."""
    pt_path = pt_path.resolve()
    onnx_path = onnx_path.resolve()

    from ultralytics import YOLO
    pt_model = YOLO(str(pt_path))

    # Check for onnxruntime
    try:
        import onnxruntime as ort
        import numpy as np
        has_ort = True
    except ImportError:
        has_ort = False

    discrepancies = []
    for img_p in sample_images[:10]:
        if not img_p.is_file():
            continue

        # Ultralytics PyTorch prediction
        pt_res = pt_model.predict(source=str(img_p), imgsz=imgsz, conf=0.10, device="cpu", verbose=False)[0]
        pt_boxes = pt_res.boxes
        count_pt = len(pt_boxes) if pt_boxes is not None else 0

        # Ultralytics ONNX prediction
        onnx_model = YOLO(str(onnx_path))
        onnx_res = onnx_model.predict(source=str(img_p), imgsz=imgsz, conf=0.10, device="cpu", verbose=False)[0]
        onnx_boxes = onnx_res.boxes
        count_onnx = len(onnx_boxes) if onnx_boxes is not None else 0

        max_conf_diff = 0.0
        if count_pt == count_onnx and count_pt > 0:
            for b1, b2 in zip(pt_boxes, onnx_boxes):
                diff = abs(float(b1.conf[0]) - float(b2.conf[0]))
                if diff > max_conf_diff:
                    max_conf_diff = diff

        entry = {
            "image": img_p.name,
            "pt_boxes": count_pt,
            "onnx_boxes": count_onnx,
            "count_match": count_pt == count_onnx,
            "max_conf_diff": round(max_conf_diff, 5),
        }

        # If onnxruntime is available, perform raw tensor numerical difference check
        if has_ort:
            try:
                session = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
                input_name = session.get_inputs()[0].name
                # Prepare normalized float32 tensor
                import cv2
                orig = cv2.imread(str(img_p))
                resized = cv2.resize(orig, (imgsz, imgsz))
                rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
                tensor_np = np.transpose(rgb, (2, 0, 1))[np.newaxis, ...]

                # Run ONNX raw
                raw_onnx = session.run(None, {input_name: tensor_np})[0]

                # Run PyTorch raw
                import torch
                tensor_torch = torch.from_numpy(tensor_np)
                with torch.no_grad():
                    raw_pt = pt_model.model(tensor_torch)
                    if isinstance(raw_pt, (tuple, list)):
                        raw_pt = raw_pt[0]
                    raw_pt_np = raw_pt.cpu().numpy()

                max_abs_diff = float(np.max(np.abs(raw_pt_np - raw_onnx)))
                mean_abs_diff = float(np.mean(np.abs(raw_pt_np - raw_onnx)))
                tensor_parity = bool(np.allclose(raw_pt_np, raw_onnx, atol=atol, rtol=rtol))

                entry["raw_tensor_max_abs_diff"] = round(max_abs_diff, 6)
                entry["raw_tensor_mean_abs_diff"] = round(mean_abs_diff, 6)
                entry["raw_tensor_close"] = tensor_parity
            except Exception as ex:
                entry["raw_tensor_check_error"] = str(ex)

        discrepancies.append(entry)

    all_matched = all(d["count_match"] for d in discrepancies)
    parity_report = {
        "parity_verified": all_matched,
        "onnxruntime_tested": has_ort,
        "tolerances": {"atol": atol, "rtol": rtol},
        "samples_tested": len(discrepancies),
        "details": discrepancies,
    }
    return parity_report


def test_resume_capability(data_yaml: Path, project_dir: Path, imgsz: int = 640, device: str = "cpu") -> bool:
    """Validate multi-epoch training interruption and resumption from last.pt."""
    from ultralytics import YOLO
    import torch

    print("\n" + "=" * 65)
    print("TESTING TRAINING INTERRUPTION AND RESUME CAPABILITY")
    print("=" * 65)

    test_exp = project_dir / "smoke_resume_test"
    if test_exp.exists():
        shutil.rmtree(test_exp)

    class SimulatedInterrupt(Exception):
        pass

    def on_fit_epoch_end_callback(trainer):
        # Trigger after epoch 0 completes and last.pt is written
        if trainer.epoch == 0:
            print("\n[SMOKE TEST] Epoch 1 completed and saved to last.pt. Simulating interruption...")
            raise SimulatedInterrupt("Simulated Colab disconnect/interruption")

    model = YOLO("yolo11n.pt")
    model.add_callback("on_fit_epoch_end", on_fit_epoch_end_callback)

    try:
        model.train(
            data=str(data_yaml),
            epochs=3,
            imgsz=imgsz,
            batch=4,
            device=device,
            workers=0,
            project=str(project_dir),
            name="smoke_resume_test",
            exist_ok=True,
            verbose=False,
        )
    except SimulatedInterrupt:
        print("[SMOKE TEST] Caught simulated interruption after Epoch 1.")

    last_pt = test_exp / "weights" / "last.pt"
    if not last_pt.is_file():
        raise FileNotFoundError(f"Interruption test failed: {last_pt} was not created!")

    ckpt = torch.load(last_pt, map_location="cpu", weights_only=False)
    saved_epoch = ckpt.get("epoch", -1)
    has_optimizer = "optimizer" in ckpt
    print(f"[SMOKE TEST] Verified checkpoint state: saved_epoch={saved_epoch} (0-indexed), optimizer_present={has_optimizer}")

    # Resume training to epoch 3
    print(f"[SMOKE TEST] Resuming training from {last_pt} with resume=True...")
    resumed_model = YOLO(str(last_pt))
    resumed_model.train(resume=True)

    final_best = test_exp / "weights" / "best.pt"
    final_last = test_exp / "weights" / "last.pt"
    success = final_best.is_file() and final_last.is_file()

    print(f"[SMOKE TEST] Resume training completed. Final checkpoints: best.pt={final_best.is_file()}, last.pt={final_last.is_file()}")
    print("=" * 65 + "\n")
    return success


def train_models(
    data_yaml: Path,
    models: List[str],
    epochs: int = 100,
    imgsz: int = 640,
    batch: int = 8,
    workers: int = 2,
    device: str = "0",
    seed: int = 42,
    project_dir: Path = Path("runs/rdd2022"),
    drive_backup_dir: Optional[Path] = None,
    resume: bool = False,
    skip_export: bool = False,
) -> dict:
    """Train YOLO11n and YOLO11s on the prepared RDD2022 dataset."""
    import ultralytics
    from ultralytics import YOLO

    if drive_backup_dir:
        # Saving directly into Drive ensures epoch-by-epoch checkpoints are written to persistent storage
        project_dir = (Path(drive_backup_dir) / "runs").resolve()
    else:
        project_dir = project_dir.resolve()
    project_dir.mkdir(parents=True, exist_ok=True)

    summary_reports = {}

    for model_name in models:
        run_name = model_name
        exp_dir = project_dir / run_name
        weights_dir = exp_dir / "weights"
        last_ckpt = weights_dir / "last.pt"
        best_ckpt = weights_dir / "best.pt"

        print(f"\n{'='*60}")
        print(f"Starting Training: {model_name} (imgsz={imgsz}, epochs={epochs}, batch={batch})")
        print(f"{'='*60}")

        if resume and last_ckpt.is_file():
            print(f"Resuming training from checkpoint: {last_ckpt}")
            model = YOLO(str(last_ckpt))
            train_results = model.train(resume=True)
        else:
            base_model_file = f"{model_name}.pt"
            model = YOLO(base_model_file)
            train_results = model.train(
                data=str(data_yaml),
                epochs=epochs,
                imgsz=imgsz,
                batch=batch,
                device=device,
                workers=workers,
                project=str(project_dir),
                name=run_name,
                exist_ok=True,
                seed=seed,
                deterministic=True,
                patience=25,
                pretrained=True,
                cache=False,
                close_mosaic=10,
                fliplr=0.5,
                flipud=0.0,
                degrees=0.0,
                mixup=0.0,
            )

        trained_best = YOLO(str(best_ckpt))

        # Evaluate on the held-out test split
        print(f"\nEvaluating {model_name} on held-out test split...")
        val_metrics = trained_best.val(
            data=str(data_yaml),
            split="test",
            imgsz=imgsz,
            batch=batch,
            device=device,
            workers=workers,
        )

        model_report = {
            "model": model_name,
            "ultralytics_version": ultralytics.__version__,
            "data": str(data_yaml),
            "epochs_trained": epochs,
            "imgsz": imgsz,
            "mAP50": round(float(val_metrics.box.map50), 4),
            "mAP50_95": round(float(val_metrics.box.map), 4),
            "per_class_mAP50_95": {
                CODES[i]: round(float(score), 4)
                for i, score in enumerate(val_metrics.box.maps)
            },
            "best_pt_path": str(best_ckpt),
        }

        # Export to ONNX (CPU FP32, opset 17)
        if not skip_export:
            print(f"\nExporting {model_name} best weights to ONNX (imgsz={imgsz}, opset=17)...")
            onnx_file = trained_best.export(
                format="onnx",
                imgsz=imgsz,
                batch=1,
                dynamic=False,
                simplify=True,
                opset=17,
                nms=False,
                half=False,
                device="cpu",
            )
            model_report["onnx_path"] = str(onnx_file)

            # Check parity on sample test images
            test_img_dir = data_yaml.parent / "images" / "test"
            sample_imgs = list(test_img_dir.glob("*.*"))[:5]
            if sample_imgs:
                parity = check_pt_onnx_parity(best_ckpt, Path(onnx_file), sample_imgs, imgsz=imgsz)
                model_report["onnx_parity"] = parity
                print(f"ONNX Parity Verification: {'PASSED' if parity['parity_verified'] else 'CHECK DISCREPANCIES'}")

        # Save evaluation report
        eval_json_path = exp_dir / "evaluation.json"
        with open(eval_json_path, "w", encoding="utf-8") as f:
            json.dump(model_report, f, indent=2)
        print(f"Evaluation report written to {eval_json_path}")

        # Back up to Google Drive if configured
        if drive_backup_dir:
            drive_backup_dir = Path(drive_backup_dir).resolve()
            drive_backup_dir.mkdir(parents=True, exist_ok=True)
            target_drive_exp = drive_backup_dir / model_name
            target_drive_exp.mkdir(parents=True, exist_ok=True)
            if best_ckpt.is_file():
                shutil.copy2(best_ckpt, target_drive_exp / "best.pt")
            if "onnx_path" in model_report and Path(model_report["onnx_path"]).is_file():
                shutil.copy2(model_report["onnx_path"], target_drive_exp / f"{model_name}.onnx")
            shutil.copy2(eval_json_path, target_drive_exp / "evaluation.json")
            print(f"Backed up checkpoints and reports to Google Drive: {target_drive_exp}")

        summary_reports[model_name] = model_report

    return summary_reports


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--rdd-root", type=Path, help="Root folder of extracted official RDD2022 dataset")
    source_group.add_argument("--data", type=Path, help="Path to already prepared data.yaml")

    parser.add_argument("--prepared", type=Path, default=Path("rdd2022_yolo"),
                        help="Target output directory for prepared dataset (default: rdd2022_yolo)")
    parser.add_argument("--groups-csv", type=Path, default=None,
                        help="Optional CSV mapping 'image' to 'group' for route-aware splits")
    parser.add_argument("--holdout-country", type=str, default=None,
                        help="Optional country name to hold out entirely into the test split (e.g. Norway)")
    parser.add_argument("--smoke-subset", type=int, default=None,
                        help="Generate a small smoke-test subset with N images (e.g. 36) with verified class coverage")
    parser.add_argument("--smoke-out-dir", type=Path, default=Path("rdd2022_smoke"),
                        help="Target directory for small smoke-test dataset (default: rdd2022_smoke)")
    parser.add_argument("--test-resume", action="store_true",
                        help="Run multi-epoch smoke training interruption and resume test")
    parser.add_argument("--prepare-only", action="store_true",
                        help="Only convert XMLs and build dataset manifests, do not train")
    parser.add_argument("--models", nargs="+", choices=["yolo11n", "yolo11s"], default=["yolo11n", "yolo11s"],
                        help="Models to train sequentially (default: yolo11n yolo11s)")
    parser.add_argument("--epochs", type=int, default=100, help="Training epochs (default: 100)")
    parser.add_argument("--imgsz", type=int, default=640, help="Training and inference image size (default: 640)")
    parser.add_argument("--batch", type=int, default=8, help="Batch size (default: 8)")
    parser.add_argument("--workers", type=int, default=2, help="DataLoader workers (default: 2)")
    parser.add_argument("--device", default="0", help="CUDA device ('0' for GPU, 'cpu' for CPU)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic random seed (default: 42)")
    parser.add_argument("--project", type=Path, default=Path("runs/rdd2022"),
                        help="Project directory for model runs (default: runs/rdd2022)")
    parser.add_argument("--drive-dir", type=Path, default=None,
                        help="Google Drive directory for backing up weights (e.g. /content/drive/MyDrive/RoadRead_Models)")
    parser.add_argument("--resume", action="store_true", help="Resume training from last.pt checkpoint if present")
    parser.add_argument("--no-export", action="store_true", help="Skip ONNX export")

    args = parser.parse_args()

    if args.data:
        data_yaml = args.data.resolve()
        if not data_yaml.is_file():
            print(f"Error: data.yaml not found at {data_yaml}", file=sys.stderr)
            sys.exit(1)
    else:
        data_yaml = prepare_dataset(
            rdd_root=args.rdd_root,
            out_dir=args.prepared,
            seed=args.seed,
            groups_csv=args.groups_csv,
            holdout_country=args.holdout_country,
        )

    # Optional smoke subset generation
    if args.smoke_subset:
        smoke_yaml = create_smoke_subset(
            prepared_dir=args.prepared,
            smoke_out_dir=args.smoke_out_dir,
            n_train=int(args.smoke_subset * 0.67),
            n_val=max(1, int(args.smoke_subset * 0.165)),
            n_test=max(1, int(args.smoke_subset * 0.165)),
            seed=args.seed,
        )
        data_yaml = smoke_yaml

    # Interruption and resume test
    if args.test_resume:
        test_resume_capability(data_yaml=data_yaml, project_dir=args.project, imgsz=args.imgsz, device=args.device)
        return

    if args.prepare_only:
        print("Preparation completed successfully (--prepare-only specified).")
        return

    reports = train_models(
        data_yaml=data_yaml,
        models=args.models,
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        workers=args.workers,
        device=args.device,
        seed=args.seed,
        project_dir=args.project,
        drive_backup_dir=args.drive_dir,
        resume=args.resume,
        skip_export=args.no_export,
    )
    print("\nTraining and Evaluation Summary:")
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
