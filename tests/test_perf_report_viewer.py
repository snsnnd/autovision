"""Pure-data tests for the standalone perf report viewer (no Tk window)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "perf_report_viewer", ROOT / "tools" / "perf_report_viewer.py"
)
assert SPEC and SPEC.loader
viewer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = viewer
SPEC.loader.exec_module(viewer)


class PerfReportViewerTests(unittest.TestCase):
    def test_build_series_from_metrics_map_and_fallback(self) -> None:
        report = {
            "primary_metric_key": "A.time",
            "metrics": {
                "A.time": {
                    "summary": {"count": 2},
                    "samples": [
                        {"frame_index": 1, "value": 10, "counter": 1, "observed_at": "t1"},
                        {"frame_index": 2, "value": 20.5, "counter": 2, "observed_at": "t2"},
                    ],
                    "discarded_samples": [
                        {"frame_index": 0, "value": 99, "counter": 0, "observed_at": "t0"},
                    ],
                },
                "A.status": {
                    "samples": [{"frame_index": 1, "value": "ok"}],
                },
            },
        }
        series_map, primary = viewer.build_series(report)
        self.assertEqual(primary, "A.time")
        self.assertEqual(set(series_map), {"A.time", "A.status"})
        self.assertEqual([p.value for p in series_map["A.time"].points], [10.0, 20.5])
        self.assertEqual([p.x for p in series_map["A.time"].points], [1.0, 2.0])
        self.assertEqual(len(series_map["A.time"].discarded), 1)
        self.assertEqual(series_map["A.time"].discarded[0].value, 99.0)
        self.assertEqual(series_map["A.status"].numeric, [])

        flat_map, flat_primary = viewer.build_series(
            {
                "metric_key": "B.time",
                "samples": [{"frame_index": 3, "processing_time_us": 42}],
            }
        )
        self.assertEqual(flat_primary, "B.time")
        self.assertEqual(flat_map["B.time"].points[0].value, 42.0)

    def test_load_report_and_nearest_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(
                json.dumps({"metric_key": "M", "samples": [{"frame_index": 1, "value": 1}]}),
                encoding="utf-8",
            )
            report = viewer.load_report(path)
        self.assertEqual(report["metric_key"], "M")
        self.assertEqual(viewer.nearest_index([0.0, 10.0, 20.0], 11.0), 1)
        self.assertEqual(viewer.nearest_index([0.0, 10.0, 20.0], 19.0), 2)
        self.assertEqual(viewer.nearest_index([], 5.0), 0)


if __name__ == "__main__":
    unittest.main()
