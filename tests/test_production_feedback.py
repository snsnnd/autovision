"""Production NG/drift feedback trigger contracts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import drift, experiment_store, production_feedback
from vision_cli.errors import UsageError


def _rec(
    index: int,
    status: str,
    *,
    captured_at: float | None = 1000.0,
    score: float | None = None,
    capture_id: str | None = None,
) -> dict:
    record = {
        "capture_id": capture_id or f"cap-{index}",
        "status": status,
    }
    if captured_at is not None:
        record["captured_at"] = captured_at
    if score is not None:
        record["metrics"] = {"score": score}
    return record


class ProductionFeedbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name) / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trigger_files(self) -> list[Path]:
        base = self.state / "experiments" / "triggers"
        return sorted(base.glob("*.json")) if base.is_dir() else []

    def test_retune_trigger_then_idempotent_until_new_ng(self) -> None:
        records = [
            _rec(index, "ng" if index < 5 else "ok", captured_at=1000.0 + index)
            for index in range(10)
        ]
        first = production_feedback.evaluate(
            self.state,
            project="demo",
            records=records,
            now=2000.0,
            min_samples=5,
            ng_rate_threshold=0.05,
        )
        self.assertTrue(first["triggered"])
        self.assertEqual(len(first["triggers"]), 1)
        trigger = first["triggers"][0]
        self.assertEqual(trigger["kind"], "retune_trigger")
        self.assertEqual(trigger["status"], "recorded")
        self.assertFalse(trigger.get("duplicate", False))
        self.assertTrue(trigger["payload"]["record_only"])
        self.assertEqual(trigger["payload"]["window_end_epoch"], 2000.0)
        self.assertEqual(len(self._trigger_files()), 1)

        second = production_feedback.evaluate(
            self.state,
            project="demo",
            records=records,
            now=2100.0,
            min_samples=5,
            ng_rate_threshold=0.05,
        )
        self.assertFalse(second["triggered"])
        self.assertEqual(second["reason"], "no_new_ng_samples")
        self.assertEqual(len(second["triggers"]), 0)
        self.assertEqual(len(self._trigger_files()), 1)

        # Five genuinely new samples, one of them NG.
        new_records = list(records) + [
            _rec(10, "ng", captured_at=2200.0, capture_id="new-ng"),
            *[_rec(11 + offset, "ok", captured_at=2201.0 + offset) for offset in range(4)],
        ]
        third = production_feedback.evaluate(
            self.state,
            project="demo",
            records=new_records,
            now=2500.0,
            min_samples=5,
            ng_rate_threshold=0.05,
        )
        self.assertTrue(third["triggered"])
        self.assertEqual(len(third["triggers"]), 1)
        self.assertNotEqual(third["triggers"][0]["id"], trigger["id"])
        self.assertEqual(len(self._trigger_files()), 2)

    def test_dataset_refresh_trigger_is_idempotent(self) -> None:
        records = [_rec(index, "ok", captured_at=1000.0 + index) for index in range(5)]
        first = production_feedback.evaluate(
            self.state,
            project="drift-project",
            records=records,
            drift_verdict="drift",
            now=2000.0,
            min_samples=5,
        )
        self.assertTrue(first["triggered"])
        self.assertEqual(len(first["triggers"]), 1)
        trigger = first["triggers"][0]
        self.assertEqual(trigger["kind"], "dataset_refresh_trigger")
        self.assertEqual(trigger["payload"]["drift_verdict"], "drift")
        self.assertFalse(first["conditions"]["retune"])

        second = production_feedback.evaluate(
            self.state,
            project="drift-project",
            records=records,
            drift_verdict="drift",
            now=2100.0,
            min_samples=5,
        )
        self.assertTrue(second["triggered"])
        self.assertTrue(second["triggers"][0].get("duplicate"))
        self.assertEqual(second["reason"], "duplicate_trigger")
        self.assertEqual(len(self._trigger_files()), 1)

    def test_baseline_drift_input_creates_dataset_refresh_trigger(self) -> None:
        stable = [
            _rec(index, "ok", captured_at=1000.0 + index, score=9.5 if index % 2 else 10.5)
            for index in range(40)
        ]
        shifted = [
            _rec(index, "ok", captured_at=2000.0 + index, score=16.0)
            for index in range(40)
        ]
        result = production_feedback.evaluate(
            self.state,
            project="baseline-project",
            records=shifted,
            baseline=drift.build_baseline(stable),
            drift_options={"min_baseline_samples": 10, "min_recent_samples": 10},
            now=3000.0,
            min_samples=5,
        )
        self.assertEqual(result["drift"]["verdict"], "drift")
        self.assertTrue(result["conditions"]["dataset_refresh"])
        self.assertFalse(result["conditions"]["retune"])
        self.assertEqual(result["triggers"][0]["kind"], "dataset_refresh_trigger")

    def test_record_only_default_and_explicit_enqueue(self) -> None:
        records = [
            _rec(index, "ng" if index < 3 else "ok", captured_at=1000.0 + index)
            for index in range(6)
        ]
        calls: list[dict] = []

        def enqueue(job: dict) -> dict:
            calls.append(job)
            return {"job_id": "job-1"}

        record_only = production_feedback.evaluate(
            self.state,
            project="record-only",
            records=records,
            now=2000.0,
            min_samples=5,
            allow_enqueue=False,
            enqueue=enqueue,
        )
        self.assertTrue(record_only["record_only"])
        self.assertFalse(record_only["enqueue_enabled"])
        self.assertEqual(calls, [])
        self.assertEqual(record_only["triggers"][0]["status"], "recorded")

        enqueued = production_feedback.evaluate(
            self.state,
            project="enqueue-project",
            records=records,
            now=2000.0,
            min_samples=5,
            allow_enqueue=True,
            enqueue=enqueue,
        )
        self.assertFalse(enqueued["record_only"])
        self.assertTrue(enqueued["enqueue_enabled"])
        self.assertEqual(len(calls), 1)
        job = calls[0]
        self.assertEqual(job["type"], "retune")
        self.assertEqual(job["project"], "enqueue-project")
        self.assertIn("trigger_id", job)
        self.assertNotIn("argv", job)
        self.assertEqual(enqueued["triggers"][0]["status"], "enqueued")
        self.assertEqual(
            enqueued["triggers"][0]["enqueue_result"]["job_id"], "job-1"
        )

        # No new NG samples -> no new trigger and no duplicate job submission.
        repeated = production_feedback.evaluate(
            self.state,
            project="enqueue-project",
            records=records,
            now=2100.0,
            min_samples=5,
            allow_enqueue=True,
            enqueue=enqueue,
        )
        self.assertFalse(repeated["triggered"])
        self.assertEqual(len(calls), 1)

    def test_enqueue_failure_still_persists_trigger(self) -> None:
        records = [
            _rec(index, "ng" if index < 3 else "ok", captured_at=1000.0 + index)
            for index in range(6)
        ]

        def broken(_job: dict) -> dict:
            raise RuntimeError("daemon offline")

        result = production_feedback.evaluate(
            self.state,
            project="broken-enqueue",
            records=records,
            now=2000.0,
            min_samples=5,
            allow_enqueue=True,
            enqueue=broken,
        )
        self.assertTrue(result["triggered"])
        trigger = result["triggers"][0]
        self.assertEqual(trigger["status"], "enqueue_failed")
        self.assertIn("daemon offline", trigger["enqueue_result"]["error"])
        self.assertEqual(len(self._trigger_files()), 1)

    def test_no_trigger_without_sufficient_ng(self) -> None:
        records = [_rec(index, "ok", captured_at=1000.0 + index) for index in range(20)]
        result = production_feedback.evaluate(
            self.state,
            project="no-ng",
            records=records,
            now=2000.0,
            min_samples=5,
        )
        self.assertFalse(result["triggered"])
        self.assertEqual(result["triggers"], [])
        self.assertEqual(result["reason"], "ng_rate_below_threshold")
        self.assertEqual(self._trigger_files(), [])

    def test_missing_timestamps_are_reported_and_not_recounted(self) -> None:
        records = [
            _rec(index, "ng" if index < 5 else "ok", captured_at=None)
            for index in range(10)
        ]
        first = production_feedback.evaluate(
            self.state,
            project="no-time",
            records=records,
            now=2000.0,
            min_samples=5,
        )
        self.assertTrue(first["triggered"])
        second = production_feedback.evaluate(
            self.state,
            project="no-time",
            records=records,
            now=2100.0,
            min_samples=5,
        )
        self.assertFalse(second["triggered"])
        self.assertEqual(second["window"]["missing_new_timestamps"], len(records))

    def test_validation_errors(self) -> None:
        with self.assertRaises(UsageError):
            production_feedback.evaluate(self.state, project="", records=[])
        with self.assertRaises(UsageError):
            production_feedback.evaluate(self.state, project="p", records=None)
        with self.assertRaises(UsageError):
            production_feedback.evaluate(
                self.state,
                project="p",
                records=[],
                allow_enqueue=True,
            )
        with self.assertRaises(UsageError):
            production_feedback.evaluate(
                self.state,
                project="p",
                records=[],
                ng_rate_threshold=2.0,
            )

    def test_result_is_json_serializable_and_has_no_recommendation(self) -> None:
        records = [
            _rec(index, "ng" if index < 2 else "ok", captured_at=1000.0 + index)
            for index in range(5)
        ]
        result = production_feedback.evaluate(
            self.state,
            project="json",
            records=records,
            now=2000.0,
            min_samples=5,
        )
        encoded = json.dumps(result, allow_nan=False)
        self.assertIn('"triggered": true', encoded)
        self.assertNotIn("next_experiment", result)
        self.assertNotIn("recommendation", result)
        triggers = experiment_store.list_triggers(self.state, project="json")
        self.assertEqual(triggers["total"], 1)


if __name__ == "__main__":
    unittest.main()
