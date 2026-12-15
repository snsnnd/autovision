"""Distribution drift profiling and verdict contracts."""

from __future__ import annotations

import json
import unittest

from vision_cli import drift


def _rec(
    status: str,
    score: float | None = None,
    index: int = 0,
    *,
    image_bytes: float | None = None,
    width: float | None = None,
    height: float | None = None,
    sha: str | None = None,
) -> dict:
    record: dict = {
        "capture_id": f"cap-{index}",
        "status": status,
        "captured_at": 1000.0 + index,
        "metrics": {},
    }
    if score is not None:
        record["metrics"]["score"] = score
    if image_bytes is not None:
        record["image_bytes"] = image_bytes
    if width is not None or height is not None:
        record["image_size"] = [width, height, 8]
    if sha is not None:
        record["image_sha256"] = sha
    return record


def _stable(rows: int = 60) -> list[dict]:
    return [
        _rec("ok" if index % 20 else "ng", float(index % 10), index)
        for index in range(rows)
    ]


class DriftTests(unittest.TestCase):
    def test_profile_counts_metrics_and_image_metadata(self) -> None:
        records = [
            _rec("ok", 1.0, 0, image_bytes=100, width=640, height=480, sha="a"),
            _rec("ng", 2.0, 1, image_bytes=300, width=640, height=480, sha="a"),
            _rec("ng", 3.0, 2),
            _rec("unknown", None, 3),
        ]
        profile = drift.profile_records(records)
        self.assertEqual(profile["sample_count"], 4)
        self.assertEqual(profile["ok_count"], 1)
        self.assertEqual(profile["ng_count"], 2)
        self.assertEqual(profile["unknown_count"], 1)
        self.assertAlmostEqual(profile["ng_rate"], 2 / 3, places=6)
        metric = profile["metrics"]["score"]
        self.assertEqual(metric["count"], 3)
        self.assertAlmostEqual(metric["mean"], 2.0, places=6)
        self.assertAlmostEqual(metric["min"], 1.0, places=6)
        self.assertAlmostEqual(metric["max"], 3.0, places=6)
        self.assertAlmostEqual(metric["p95"], 2.9, places=6)
        self.assertGreaterEqual(len(metric["histogram"]["edges"]), 2)
        self.assertEqual(profile["image"]["with_image"], 2)
        self.assertAlmostEqual(profile["image"]["mean_bytes"], 200.0)
        self.assertAlmostEqual(profile["image"]["mean_width"], 640.0)
        self.assertEqual(profile["image"]["distinct_sha256"], 1)
        self.assertEqual(profile["captured_at_range"]["start"], 1000.0)
        self.assertEqual(profile["captured_at_range"]["end"], 1003.0)

    def test_stable_window_when_distribution_is_unchanged(self) -> None:
        baseline = drift.build_baseline(_stable(), name="base")
        report = drift.compare_window(
            baseline,
            _stable(),
            min_baseline_samples=20,
            min_recent_samples=20,
        )
        self.assertEqual(report["verdict"], "stable")
        self.assertFalse(report["retune_suggested"])
        self.assertTrue(report["sufficiency"]["sufficient"])
        self.assertIsNotNone(report["metrics"]["score"]["psi"])
        self.assertAlmostEqual(report["metrics"]["score"]["mean_delta"], 0.0, places=6)
        json.dumps(report, allow_nan=False)

    def test_ng_rate_watch_and_drift_verdicts(self) -> None:
        baseline = [
            _rec("ng" if index < 5 else "ok", float(index % 10), index)
            for index in range(100)
        ]
        watch_recent = [
            _rec("ng" if index < 8 else "ok", float(index % 10), index)
            for index in range(100)
        ]
        watch = drift.compare_window(
            drift.build_baseline(baseline),
            watch_recent,
            min_baseline_samples=20,
            min_recent_samples=20,
        )
        self.assertEqual(watch["verdict"], "watch")
        self.assertAlmostEqual(watch["deltas"]["ng_rate"], 0.03, places=6)

        drift_recent = [
            _rec("ng" if index < 20 else "ok", float(index % 10), index)
            for index in range(100)
        ]
        report = drift.compare_window(
            drift.build_baseline(baseline),
            drift_recent,
            min_baseline_samples=20,
            min_recent_samples=20,
        )
        self.assertEqual(report["verdict"], "drift")
        self.assertTrue(report["retune_suggested"])
        self.assertTrue(any("ng_rate_delta" in reason for reason in report["reasons"]))

    def test_metric_mean_shift_and_psi_drive_drift(self) -> None:
        baseline = [
            _rec("ok", 9.5 if index % 2 else 10.5, index) for index in range(60)
        ]
        recent = [_rec("ok", 15.0, index) for index in range(60)]
        report = drift.compare_window(
            drift.build_baseline(baseline),
            recent,
            min_baseline_samples=20,
            min_recent_samples=20,
        )
        self.assertEqual(report["verdict"], "drift")
        metric = report["metrics"]["score"]
        self.assertGreater(metric["mean_delta"], 0)
        self.assertIsNotNone(metric["psi"])
        self.assertGreater(metric["psi"], 0.25)
        self.assertGreater(metric["mean_effect"], 1.0)
        self.assertTrue(any("metric=score" in reason for reason in report["reasons"]))

    def test_insufficient_data_verdict(self) -> None:
        report = drift.compare_window(
            drift.build_baseline(_stable(5)),
            _stable(4),
            min_baseline_samples=30,
            min_recent_samples=30,
        )
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertFalse(report["sufficiency"]["baseline_sufficient"])
        self.assertFalse(report["sufficiency"]["recent_sufficient"])
        self.assertTrue(any("baseline_samples" in reason for reason in report["reasons"]))
        self.assertTrue(any("recent_samples" in reason for reason in report["reasons"]))

    def test_accepts_raw_baseline_records_and_filtered_metrics(self) -> None:
        report = drift.compare_window(
            _stable(40),
            _stable(40),
            metric_names=["score"],
            min_baseline_samples=10,
            min_recent_samples=10,
        )
        self.assertEqual(list(report["metrics"]), ["score"])
        self.assertEqual(report["verdict"], "stable")

    def test_noise_metric_and_zero_baseline_are_reported_factually(self) -> None:
        baseline = [_rec("ok", 0.0, index) for index in range(20)]
        recent = [_rec("ok", 1.0, index) for index in range(20)]
        report = drift.compare_window(
            drift.build_baseline(baseline),
            recent,
            min_baseline_samples=10,
            min_recent_samples=10,
        )
        metric = report["metrics"]["score"]
        self.assertIsNone(metric["mean_effect"])
        self.assertIsNotNone(metric["mean_delta"])
        self.assertTrue(
            any("variance/mean is zero" in reason for reason in report["reasons"])
        )
        self.assertNotIn("retune_params", report)
        json.dumps(report, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
