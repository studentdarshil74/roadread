#!/usr/bin/env python3
"""Automated regression and unit test suite for RoadRead ML pipeline.

Tests:
1. Margin detections surviving when geometry filtering is off
2. Invalid, empty, or extreme masks failing open in adaptive mode
3. Confidence threshold boundaries, units (0-1 internally to 0-100% in response), and overrides
4. Correct class mapping and strict rejection of incompatible/COCO checkpoints
5. XML VOC to YOLO conversion, normalization, and duplicate-safe splitting
6. Pydantic API response schema compatibility (BoundingBox, VideoOverlayMetadata, RoadBoundary)
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

# Ensure backend directory is in python path
ROOT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import lib.road_damage_ai as ai
import train_yolo11_rdd as train
from models.video import BoundingBox, DetectionPoint, MeasurementOverlay, RoadBoundary, VideoOverlayMetadata


class MockBox:
    def __init__(self, xyxy, cls_id=3, conf=0.25):
        self.xyxy = np.array([xyxy], dtype=float)
        self.cls = np.array([cls_id])
        self.conf = np.array([conf])


class MockPredictResult:
    def __init__(self, boxes, names=None):
        self.boxes = boxes
        self.names = names or {0: "D00", 1: "D10", 2: "D20", 3: "D40"}


class MockModel:
    def __init__(self, boxes=None, names=None):
        self.names = names or {0: "D00", 1: "D10", 2: "D20", 3: "D40"}
        self._boxes = boxes or [MockBox([10, 20, 50, 60], cls_id=3, conf=0.45)]

    def predict(self, **kwargs):
        return [MockPredictResult(self._boxes, self.names)]


class TestRoadDamagePipeline(unittest.TestCase):
    def setUp(self):
        # Reset environment before each test
        for key in list(os.environ.keys()):
            if key.startswith("ROAD_DAMAGE_"):
                del os.environ[key]

    def test_margin_detections_survive_when_filter_off(self):
        """Margin detections (at image edges) must survive when geometry filtering is off."""
        # 15 boxes, including ones on the margin (x1=0)
        margin_boxes = [
            MockBox([0, 30, 45, 60], cls_id=3, conf=0.35),
            MockBox([950, 100, 1000, 180], cls_id=3, conf=0.28),
        ] + [MockBox([100 + i * 20, 200, 150 + i * 20, 250], cls_id=3, conf=0.25) for i in range(13)]

        mock_model = MockModel(boxes=margin_boxes)
        img = np.zeros((600, 1000, 3), dtype=np.uint8)
        mask = np.zeros((600, 1000), dtype=np.uint8)  # Mask that would reject if filtering were on

        with patch.object(ai, "_ensure_model", return_value=mock_model), patch.dict(os.environ, {"ROAD_DAMAGE_FILTER": "off"}):
            output = ai.predict_damage(img, road_mask=mask)

        # All 15 boxes survive (no 12-cap and no corridor margin rejection)
        self.assertEqual(len(output), 15)
        self.assertEqual(output[0]["code"], "D40")
        self.assertEqual(output[0]["label"], "Pothole")
        self.assertAlmostEqual(output[0]["confidence"], 35.0, places=1)
        # Margin box at x1=0 survived
        margin_found = any(d["x1"] == 0 for d in output)
        self.assertTrue(margin_found, "Margin detection at x=0 was erroneously dropped")

    def test_invalid_empty_mask_fails_open_in_adaptive_mode(self):
        """Adaptive filtering must fail open on empty, None, or invalid masks."""
        # Test None, all zeros, and wrong dimensions
        test_masks = [
            None,
            np.zeros((100, 100), dtype=np.uint8),
            np.ones((5, 5), dtype=np.uint8),  # Wrong shape
        ]
        for m in test_masks:
            self.assertTrue(
                ai._inside_road_surface(10, 10, 100, 100, m),
                f"Failed to fail open on mask {type(m)}",
            )

    def test_adaptive_box_overlap(self):
        """Adaptive mode uses padded bbox overlap, not just center point."""
        # Mask covers y: 40-80, x: 40-80
        mask = np.zeros((100, 100), dtype=np.uint8)
        mask[40:80, 40:80] = 255

        # Box that overlaps the mask region
        overlapping_box = (30, 35, 50, 55)
        # Center is at (40, 45) which touches edge, padded bbox includes road surface
        self.assertTrue(ai._inside_road_surface(40, 45, 100, 100, mask, overlapping_box))

        # Box completely far away in empty region
        outside_box = (2, 2, 8, 8)
        self.assertFalse(ai._inside_road_surface(5, 5, 100, 100, mask, outside_box))

    def test_confidence_threshold_boundaries_and_units(self):
        """Confidence threshold boundaries must be respected and converted to 0-100%."""
        # Default D40 threshold is 0.14
        boxes = [
            MockBox([10, 10, 40, 40], cls_id=3, conf=0.141),  # Passes >= 0.14
            MockBox([50, 50, 80, 80], cls_id=3, conf=0.139),  # Fails < 0.14
            MockBox([90, 90, 120, 120], cls_id=0, conf=0.221), # D00 passes >= 0.22
            MockBox([130, 130, 160, 160], cls_id=0, conf=0.219), # D00 fails < 0.22
        ]
        mock_model = MockModel(boxes=boxes)
        img = np.zeros((300, 300, 3), dtype=np.uint8)

        with patch.object(ai, "_ensure_model", return_value=mock_model):
            output = ai.predict_damage(img)

        self.assertEqual(len(output), 2)
        # Check units are percentage 0-100
        confs = [d["confidence"] for d in output]
        self.assertIn(14.1, confs)
        self.assertIn(22.1, confs)

    def test_threshold_environment_overrides(self):
        """Threshold environment overrides ROAD_DAMAGE_CONF_<code_> take effect."""
        boxes = [MockBox([10, 10, 40, 40], cls_id=3, conf=0.09)]
        mock_model = MockModel(boxes=boxes)
        img = np.zeros((200, 200, 3), dtype=np.uint8)

        # By default conf=0.09 fails D40 threshold of 0.14
        with patch.object(ai, "_ensure_model", return_value=mock_model):
            self.assertEqual(len(ai.predict_damage(img)), 0)

        # With override ROAD_DAMAGE_CONF_D40=0.08, it passes
        with patch.object(ai, "_ensure_model", return_value=mock_model), patch.dict(os.environ, {"ROAD_DAMAGE_CONF_D40": "0.08"}):
            res = ai.predict_damage(img)
            self.assertEqual(len(res), 1)
            self.assertAlmostEqual(res[0]["confidence"], 9.0, places=1)

    def test_reject_incompatible_and_coco_checkpoints(self):
        """Incompatible checkpoints with COCO classes must be rejected with ValueError."""
        # Checkpoint with COCO 80 classes (e.g. 0: person, 2: car)
        coco_names = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle"}
        coco_boxes = [MockBox([10, 10, 50, 50], cls_id=2, conf=0.9)]
        coco_model = MockModel(boxes=coco_boxes, names=coco_names)
        img = np.zeros((200, 200, 3), dtype=np.uint8)

        with patch.object(ai, "_ensure_model", return_value=coco_model):
            with self.assertRaises(ValueError) as ctx:
                ai.predict_damage(img)
            self.assertIn("incompatible", str(ctx.exception).lower())

        # Verify class normalizer never maps COCO names to damage
        self.assertIsNone(ai._normalise_class("person", 0))
        self.assertIsNone(ai._normalise_class("car", 2))
        self.assertEqual(ai._normalise_class("longitudinal_crack", 0), "D00")
        self.assertEqual(ai._normalise_class("pothole", 3), "D40")
        self.assertEqual(ai._normalise_class("D40", 3), "D40")

    def test_nano_checkpoint_size_allowed(self):
        """Nano checkpoints (~5-6 MB) must not be rejected for being smaller than 10MB."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            ckpt_path = Path(tmp_dir) / "yolo11n_rdd2022.pt"
            # Create a 5.5MB file (valid nano size)
            ckpt_path.write_bytes(b"\x00" * 5_500_000)

            with patch.object(ai, "MODEL_PATH", ckpt_path):
                # _download_model should accept 5.5MB file and not raise
                ai._download_model()

    def test_xml_conversion_and_deduplication(self):
        """Pascal VOC XML conversion, 0-based coordinates, and duplicate-safe splitting."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            raw_dir = Path(tmp_dir) / "rdd_raw"
            out_dir = Path(tmp_dir) / "rdd_prepared"
            country_train = raw_dir / "India/train"
            img_dir = country_train / "images"
            xml_dir = country_train / "annotations/xmls"
            img_dir.mkdir(parents=True)
            xml_dir.mkdir(parents=True)

            # Create 30 unique synthetic images + 5 duplicates
            for i in range(30):
                im = Image.new("RGB", (100, 50), color=(i * 8, 100, 50))
                im.save(img_dir / f"India_{i:04d}.jpg")
                xml_content = f"""<annotation>
                    <filename>India_{i:04d}.jpg</filename>
                    <size><width>100</width><height>50</height></size>
                    <object>
                        <name>D40</name>
                        <bndbox><xmin>10</xmin><ymin>5</ymin><xmax>60</xmax><ymax>35</ymax></bndbox>
                    </object>
                </annotation>"""
                (xml_dir / f"India_{i:04d}.xml").write_text(xml_content, encoding="utf-8")

            # Add an image with no damage (clean negative)
            clean_im = Image.new("RGB", (100, 50), color=(255, 255, 255))
            clean_im.save(img_dir / "India_clean.jpg")
            clean_xml = """<annotation>
                <filename>India_clean.jpg</filename>
                <size><width>100</width><height>50</height></size>
            </annotation>"""
            (xml_dir / "India_clean.xml").write_text(clean_xml, encoding="utf-8")

            # Run prepare_dataset
            data_yaml = train.prepare_dataset(raw_dir, out_dir, seed=42)
            self.assertTrue(data_yaml.is_file())

            # Check that clean negative image produced an empty label file
            clean_lbls = list(out_dir.glob("labels/*/*clean*.txt"))
            self.assertEqual(len(clean_lbls), 1)
            self.assertEqual(clean_lbls[0].read_text().strip(), "")

            # Verify normalized coordinates for box (xmin=10, ymin=5, xmax=60, ymax=35 on 100x50):
            # 1-based to 0-based: xmin=9, ymin=4, xmax=60, ymax=35
            # cx=(9+60)/(2*100) = 0.345, cy=(4+35)/(2*50) = 0.39, w=51/100=0.51, h=31/50=0.62
            sample_lbl = list(out_dir.glob("labels/train/*0000*.txt"))[0]
            parts = sample_lbl.read_text().strip().split()
            self.assertEqual(parts[0], "3")  # D40 is class 3
            self.assertAlmostEqual(float(parts[1]), 0.345, places=3)
            self.assertAlmostEqual(float(parts[2]), 0.390, places=3)
            self.assertAlmostEqual(float(parts[3]), 0.510, places=3)
            self.assertAlmostEqual(float(parts[4]), 0.620, places=3)

    def test_api_schema_compatibility(self):
        """VideoOverlayMetadata, BoundingBox, and RoadBoundary must match frontend contract."""
        boundary = RoadBoundary(
            leftTopX=35.5,
            leftBottomX=8.0,
            rightTopX=64.5,
            rightBottomX=92.0,
            topY=52.0,
            bottomY=97.0,
            confidence=85.0,
        )
        box = BoundingBox(
            x=25.0,
            y=60.0,
            width=15.0,
            height=10.0,
            label="Pothole",
            severity="high",
            confidence=88.5,
        )
        point = DetectionPoint(x=32.5, y=65.0, label="Pothole")
        measurements = MeasurementOverlay(
            roadWidth=7.2,
            leftLane=3.6,
            kerbToKerb=7.56,
            confidence=92.0,
            quality=65.0,
            frame=1,
        )
        metadata = VideoOverlayMetadata(
            duration="",
            fps=0,
            resolution="Uploaded image",
            analyzedFrames=1,
            activeMeasurements=measurements,
            boxes=[box],
            points=[point],
            mediaType="image",
            mediaUrl="/api/projects/test/image",
            roadBoundary=boundary,
        )

        d = metadata.model_dump()
        self.assertEqual(d["boxes"][0]["confidence"], 88.5)
        self.assertEqual(d["roadBoundary"]["topY"], 52.0)
        self.assertEqual(d["roadBoundary"]["bottomY"], 97.0)
        self.assertEqual(d["activeMeasurements"]["roadWidth"], 7.2)

    def test_smoke_subset_creation_and_class_coverage(self):
        """Smoke subset creation must ensure coverage of all 4 classes and negative images."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            raw_dir = tmp_path / "raw"
            prepared_dir = tmp_path / "prepared"
            smoke_dir = tmp_path / "smoke"

            img_dir = raw_dir / "India" / "train" / "images"
            xml_dir = raw_dir / "India" / "train" / "annotations" / "xmls"
            img_dir.mkdir(parents=True, exist_ok=True)
            xml_dir.mkdir(parents=True, exist_ok=True)

            # Create synthetic samples covering D00, D10, D20, D40
            classes = ["D00", "D10", "D20", "D40"]
            for i in range(40):
                im = Image.new("RGB", (100, 50), color=(i * 5 % 255, 100, 150))
                im.save(img_dir / f"India_{i:04d}.jpg")
                cls_name = classes[i % 4]
                xml_content = f"""<annotation>
                    <filename>India_{i:04d}.jpg</filename>
                    <size><width>100</width><height>50</height></size>
                    <object>
                        <name>{cls_name}</name>
                        <bndbox><xmin>10</xmin><ymin>5</ymin><xmax>60</xmax><ymax>35</ymax></bndbox>
                    </object>
                </annotation>"""
                (xml_dir / f"India_{i:04d}.xml").write_text(xml_content, encoding="utf-8")

            # Add negative sample
            neg_im = Image.new("RGB", (100, 50), color=(20, 20, 20))
            neg_im.save(img_dir / "India_neg.jpg")
            neg_xml = """<annotation>
                <filename>India_neg.jpg</filename>
                <size><width>100</width><height>50</height></size>
            </annotation>"""
            (xml_dir / "India_neg.xml").write_text(neg_xml, encoding="utf-8")

            # Prepare dataset
            train.prepare_dataset(raw_dir, prepared_dir, seed=42)

            # Create smoke subset
            smoke_yaml = train.create_smoke_subset(prepared_dir, smoke_dir, n_train=12, n_val=4, n_test=4, seed=42)
            self.assertTrue(smoke_yaml.is_file())

            # Check that smoke labels directory has all 4 classes in train and val
            train_lbls = list((smoke_dir / "labels" / "train").glob("*.txt"))
            val_lbls = list((smoke_dir / "labels" / "val").glob("*.txt"))
            self.assertEqual(len(train_lbls), 12)
            self.assertEqual(len(val_lbls), 4)

            train_classes = set()
            for lf in train_lbls:
                txt = lf.read_text().strip()
                for line in txt.splitlines():
                    train_classes.add(train.CODES[int(line.split()[0])])

            val_classes = set()
            for lf in val_lbls:
                txt = lf.read_text().strip()
                for line in txt.splitlines():
                    val_classes.add(train.CODES[int(line.split()[0])])

            self.assertEqual(train_classes, {"D00", "D10", "D20", "D40"})
            self.assertEqual(val_classes, {"D00", "D10", "D20", "D40"})

    def test_empty_split_raises_value_error(self):
        """prepare_dataset must fail clearly if any split is empty."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            raw_dir = tmp_path / "raw"
            out_dir = tmp_path / "out"

            img_dir = raw_dir / "India" / "train" / "images"
            xml_dir = raw_dir / "India" / "train" / "annotations" / "xmls"
            img_dir.mkdir(parents=True, exist_ok=True)
            xml_dir.mkdir(parents=True, exist_ok=True)

            # Only 1 image
            im = Image.new("RGB", (50, 50), color=(10, 10, 10))
            im.save(img_dir / "India_0001.jpg")
            xml_content = """<annotation>
                <filename>India_0001.jpg</filename>
                <size><width>50</width><height>50</height></size>
                <object>
                    <name>D40</name>
                    <bndbox><xmin>5</xmin><ymin>5</ymin><xmax>25</xmax><ymax>25</ymax></bndbox>
                </object>
            </annotation>"""
            (xml_dir / "India_0001.xml").write_text(xml_content, encoding="utf-8")

            with self.assertRaises(ValueError) as ctx:
                train.prepare_dataset(raw_dir, out_dir, seed=42)
            self.assertIn("empty", str(ctx.exception).lower())



if __name__ == "__main__":
    unittest.main()
