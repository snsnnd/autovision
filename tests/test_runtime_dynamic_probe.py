# -*- coding: utf-8 -*-
"""只读动态证据审计测试；真实JPEG夹具不等于真实宿主验收。"""
import contextlib
import copy
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from PIL import Image
except ImportError:
    Image = None

import runtime_dynamic_probe as probe


@unittest.skipUnless(Image is not None, "JPEG像素审计需要Pillow")
class DynamicEvidenceAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sample = self.root / "input.bmp"
        Image.new("L", (640, 480), 180).save(self.sample)
        patcher = patch.object(probe, "SAMPLE_HASH", hashlib.sha256(self.sample.read_bytes()).hexdigest())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.paths, self.rows = [], []
        for i, (label, roi, dimensions) in enumerate(probe.STAGES):
            image_path = self.root / (label + ".jpg")
            Image.new("L", dimensions, 180).save(image_path, quality=90)
            data = image_path.read_bytes()
            row = {
                "ok": True, "returncode": 0, "fresh": True, "component": "颜色统计工具-5",
                "attrs": {"实际均值": "180;", "区域位置": roi},
                "sync": {"component": "检测结果综合-4", "atomic_frame_id": False,
                         "frame_identity": {"id": "mvpcli-derived-fixture-%d" % i,
                                            "native": False, "verified": True,
                                            "allocator_version": 2}},
                "image": {"path": image_path.name, "width": dimensions[0], "height": dimensions[1],
                          "format": "jpg", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()},
            }
            path = self.root / (label + ".json")
            path.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
            self.paths.append(path)
            self.rows.append(row)

    def _save(self, index, row):
        self.paths[index].write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")

    def test_correct_pixels_geometry_and_identity_pass_without_side_effects(self):
        def fingerprints():
            return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                    for p in self.root.iterdir()}
        before = fingerprints()
        with patch.object(subprocess, "run") as run, patch.object(subprocess, "Popen") as popen:
            result = probe.audit_snapshots(self.sample, self.paths)
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(before, fingerprints())
        self.assertTrue(result["passed"])
        self.assertFalse(result["native"])
        self.assertEqual(len(result["records"]), 3)

    def test_black_jpeg_fails_even_with_correct_metadata_and_tool_mean(self):
        row = copy.deepcopy(self.rows[1])
        image_path = self.root / row["image"]["path"]
        Image.new("L", (120, 120), 0).save(image_path, quality=90)
        data = image_path.read_bytes()
        row["image"].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        self._save(1, row)
        with self.assertRaisesRegex(probe.AuditFailure, "像素"):
            probe.audit_snapshots(self.sample, self.paths)

    def test_unverified_or_native_identity_cannot_pass(self):
        for field, value in (("verified", False), ("native", True), ("allocator_version", 1)):
            with self.subTest(field=field):
                row = copy.deepcopy(self.rows[1])
                row["sync"]["frame_identity"][field] = value
                self._save(1, row)
                with self.assertRaises(probe.AuditFailure):
                    probe.audit_snapshots(self.sample, self.paths)

    def test_repeated_frame_identity_fails_despite_restored_identical_image(self):
        row = copy.deepcopy(self.rows[2])
        row["sync"]["frame_identity"]["id"] = self.rows[0]["sync"]["frame_identity"]["id"]
        self._save(2, row)
        with self.assertRaisesRegex(probe.AuditFailure, "重复"):
            probe.audit_snapshots(self.sample, self.paths)

    def test_stale_roi_readback_is_rejected(self):
        row = copy.deepcopy(self.rows[1])
        row["attrs"]["区域位置"] = self.rows[0]["attrs"]["区域位置"]
        self._save(1, row)
        with self.assertRaisesRegex(probe.AuditFailure, "ROI读回"):
            probe.audit_snapshots(self.sample, self.paths)

    def test_image_fingerprint_mismatch_is_rejected(self):
        row = copy.deepcopy(self.rows[1])
        row["image"]["sha256"] = "0" * 64
        self._save(1, row)
        with self.assertRaisesRegex(probe.AuditFailure, "落盘字节/指纹"):
            probe.audit_snapshots(self.sample, self.paths)

    def test_changed_sample_fingerprint_is_rejected(self):
        self.sample.write_bytes(b"changed input")
        with self.assertRaisesRegex(probe.AuditFailure, "样本指纹"):
            probe.audit_snapshots(self.sample, self.paths)

    def test_cli_validation_failure_is_single_json_object(self):
        self.paths[0].write_text("{}", encoding="utf-8")
        output = io.StringIO()
        argv = ["runtime_dynamic_probe.py", *map(str, self.paths), "--sample", str(self.sample)]
        with patch.object(probe, "__name__", "test_module"), \
                patch("sys.argv", argv), contextlib.redirect_stdout(output):
            self.assertEqual(probe.main(), 4)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["returncode"], 4)


if __name__ == "__main__":
    unittest.main()
