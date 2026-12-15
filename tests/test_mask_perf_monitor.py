from __future__ import annotations

import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import importlib.util

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mask_perf_monitor", ROOT / "tools" / "mask_perf_monitor.py")
assert SPEC and SPEC.loader
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


class MaskPerfMonitorTests(unittest.TestCase):
    def test_selects_runtime_microsecond_attribute(self) -> None:
        attrs = [
            {"name": "处理时间(us)"},
            {"name": "检测结果"},
        ]
        self.assertEqual(monitor.choose_time_attribute(attrs), "处理时间(us)")

    def test_selects_detection_counter(self) -> None:
        self.assertEqual(monitor.choose_counter_attribute([{"name": "检测总数"}]), "检测总数")
        self.assertIsNone(monitor.choose_counter_attribute([{"name": "当前结果"}]))

    def test_config_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "mask_perf_config.json"
            with patch.object(monitor, "_config_path", return_value=config_path):
                saved = monitor.save_config({"bin_dir": "D:/mvp", "auto_start": False})
                self.assertEqual(saved, config_path)
                self.assertEqual(monitor.load_saved_config()["bin_dir"], "D:/mvp")
                self.assertFalse(monitor.load_saved_config()["auto_start"])

    def test_transport_defaults_and_explicit_modes(self) -> None:
        auto = monitor._parse_args([])
        self.assertEqual(auto.transport, "auto")
        native = monitor._parse_args(["--transport", "native"])
        self.assertEqual(native.transport, "native")
        http = monitor._parse_args(["--transport", "http", "--url", "http://127.0.0.1:8080/mvp/"])
        self.assertEqual(http.transport, "http")
        legacy = monitor._parse_args(["--url", "http://127.0.0.1:8080/mvp/"])
        self.assertEqual(legacy.transport, "http")

    def test_resolve_transport_base_auto_prefers_native_and_http_override(self) -> None:
        options = monitor._parse_args([])
        options.transport = "auto"
        with patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066") as discover:
            self.assertEqual(monitor.resolve_transport_base(options), "native://127.0.0.1:18066")
            discover.assert_called_once()

        options.transport = "native"
        self.assertEqual(monitor.resolve_transport_base(options), "native://127.0.0.1:18066")

        options.transport = "http"
        options.url = "http://127.0.0.1:8080/mvp/"
        self.assertEqual(monitor.resolve_transport_base(options), "http://127.0.0.1:8080/mvp/")

    def test_runtime_defaults_to_passive_with_warmup(self) -> None:
        options = monitor._parse_args([])
        self.assertTrue(options.passive)
        self.assertEqual(options.warmup_frames, monitor.DEFAULT_WARMUP_FRAMES)
        self.assertEqual(options.sync_counter, "")
        active = monitor._parse_args(["--active", "--warmup-frames", "0"])
        self.assertFalse(active.passive)
        self.assertTrue(active.passive_explicit)
        self.assertEqual(active.warmup_frames, 0)
        self.assertTrue(active.warmup_explicit)

    def test_summary_and_report_are_reproducible(self) -> None:
        samples = [
            {"frame_index": 1, "counter": 11, "processing_time_us": 100.0, "observed_at": "x", "counter_gap": 0},
            {"frame_index": 2, "counter": 12, "processing_time_us": 200.0, "observed_at": "y", "counter_gap": 0},
            {"frame_index": 3, "counter": 13, "processing_time_us": 150.0, "observed_at": "z", "counter_gap": 0},
        ]
        summary = monitor.summarize(samples)
        self.assertEqual(summary["count"], 3)
        self.assertEqual(summary["mean_us"], 150.0)
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = monitor.write_report(
                Path(tmp),
                metadata={"component": "AI算法工具-18"},
                samples=samples,
                errors=[],
            )
            self.assertNotIn("png", artifacts)
            self.assertIn("json", artifacts)
            self.assertIn("csv", artifacts)
            for path in artifacts.values():
                self.assertTrue(Path(path).is_file(), path)
            payload = json.loads(Path(artifacts["json"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["summary"]["count"], 3)
            self.assertEqual(len(payload["samples"]), 3)
            self.assertEqual(payload["discarded_samples"], [])
            self.assertNotIn("png", payload.get("artifacts") or {})

    def test_report_keeps_warmup_frames_separate_from_summary(self) -> None:
        retained = [
            {"frame_index": 2, "counter": 2, "processing_time_us": 100.0, "observed_at": "b", "counter_gap": 0},
        ]
        discarded = [
            {"frame_index": 1, "counter": 1, "processing_time_us": 400.0, "observed_at": "a", "counter_gap": 0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = monitor.write_report(
                Path(tmp),
                metadata={"warmup_frames": 1, "discarded_sample_count": 1},
                samples=retained,
                errors=[],
                discarded_samples=discarded,
            )
            payload = json.loads(Path(artifacts["json"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["summary"]["count"], 1)
            self.assertEqual(payload["samples"][0]["processing_time_us"], 100.0)
            self.assertEqual(payload["discarded_samples"][0]["processing_time_us"], 400.0)

    def test_report_prefix_sanitizes_saved_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = monitor.write_report(
                Path(tmp),
                metadata={},
                samples=[],
                errors=[],
                report_prefix="MASK 检测/性能",
            )
            self.assertIn("MASK_检测_性能_", Path(artifacts["json"]).name)


if __name__ == "__main__":
    unittest.main()
