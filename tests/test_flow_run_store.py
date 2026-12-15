"""Durable flow run store checks; uses only temporary state directories."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import flow_run_store as store
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError


class FlowRunStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "bin",
            project_dir=self.root / "projects",
            state_dir=self.root / "state",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def create(self, run_id: str, **kwargs):
        return store.create_run(
            self.cfg,
            run_id=run_id,
            source=kwargs.pop("source", "inline"),
            vars_map=kwargs.pop("vars_map", {"project": "demo"}),
            spec=kwargs.pop("spec", {"steps": [{"id": "first", "sleep_ms": 0}]}),
            step_ids=kwargs.pop("step_ids", ["first"]),
            **kwargs,
        )

    def test_run_id_is_one_safe_segment(self) -> None:
        for bad in ("", " ", "../escape", "a/b", "a\\b", ".hidden", "..", "a.json", "x" * 200):
            with self.subTest(run_id=bad), self.assertRaises(UsageError):
                store.normalize_run_id(bad)
        self.assertEqual(store.normalize_run_id("abc_123-DEF"), "abc_123-DEF")
        with self.assertRaises(UsageError):
            store.read_run(self.cfg, "../escape")

    def test_atomic_roundtrip_schema_and_paths(self) -> None:
        record = self.create("run-a", now="2026-01-01T00:00:00.000+00:00")
        path = store.run_path(self.cfg, "run-a")
        self.assertEqual(path, self.cfg.state_dir / "flow_runs" / "run-a.json")
        self.assertTrue(path.is_file())
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, record)
        self.assertEqual(record["schema_version"], store.SCHEMA_VERSION)
        self.assertEqual(record["status"], store.STATUS_RUNNING)
        self.assertEqual(record["next_step"], "first")
        self.assertEqual(record["vars"], {"project": "demo"})
        for key in (
            "run_id", "status", "source", "vars", "step_results", "completed_steps",
            "next_step", "pause_reason", "created_at", "updated_at", "plan_summary",
            "finally_executed", "on_error_executed",
        ):
            self.assertIn(key, record)

        loaded = store.read_run(self.cfg, "run-a")
        self.assertEqual(loaded, record)
        self.assertIsNot(loaded, record)

        updated = store.update_run(
            self.cfg,
            "run-a",
            status=store.STATUS_PAUSED,
            pause_reason="stop_after",
            completed_steps=["first"],
            step_results={"first": {"id": "first", "op": "flow.sleep", "ok": True, "returncode": 0, "data": {}}},
            next_step="second",
            now="2026-01-01T00:00:05.000+00:00",
        )
        self.assertEqual(updated["status"], store.STATUS_PAUSED)
        self.assertEqual(updated["updated_at"], "2026-01-01T00:00:05.000+00:00")
        self.assertEqual(updated["created_at"], record["created_at"])
        self.assertEqual(store.read_run(self.cfg, "run-a")["next_step"], "second")

        leftovers = [p.name for p in path.parent.iterdir() if p.suffix != ".json"]
        self.assertEqual(leftovers, [])

    def test_refuses_to_overwrite_existing_record(self) -> None:
        self.create("run-a")
        before = store.run_path(self.cfg, "run-a").read_bytes()
        with self.assertRaises(store.FlowRunStoreError):
            self.create("run-a")
        self.assertEqual(store.run_path(self.cfg, "run-a").read_bytes(), before)

    def test_atomic_write_failure_leaves_original_intact(self) -> None:
        self.create("run-a")
        path = store.run_path(self.cfg, "run-a")
        before = path.read_bytes()
        with patch.object(store.os, "replace", side_effect=OSError("replace boom")):
            with self.assertRaises(OSError):
                store.update_run(self.cfg, "run-a", status=store.STATUS_PAUSED)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(store.read_run(self.cfg, "run-a")["status"], store.STATUS_RUNNING)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.suffix != ".json"], [])

    def test_corrupt_file_is_never_overwritten_or_deleted(self) -> None:
        path = store.run_path(self.cfg, "broken")
        path.parent.mkdir(parents=True, exist_ok=True)
        original = b'{"run_id": "broken", "status": '
        path.write_bytes(original)

        with self.assertRaises(store.FlowRunStoreError) as ctx:
            store.read_run(self.cfg, "broken")
        self.assertIn("损坏", str(ctx.exception))
        with self.assertRaises(store.FlowRunStoreError):
            store.update_run(self.cfg, "broken", status=store.STATUS_PAUSED)
        with self.assertRaises(store.FlowRunStoreError):
            self.create("broken")
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(path.is_file())

        summaries = store.list_run_summaries(self.cfg)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["run_id"], "broken")
        self.assertEqual(summaries[0]["status"], "corrupt")
        self.assertTrue(summaries[0]["corrupt"])
        self.assertTrue(path.is_file())

    def test_schema_violations_are_reported_as_corrupt(self) -> None:
        path = store.run_path(self.cfg, "weird")
        path.parent.mkdir(parents=True, exist_ok=True)
        for payload in (
            [],
            {"run_id": "weird", "status": "running"},
            {"run_id": "weird", "schema_version": 1, "status": "unknown"},
            {"run_id": "other", "schema_version": 1, "status": "running"},
        ):
            with self.subTest(payload=payload):
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(store.FlowRunStoreError):
                    store.read_run(self.cfg, "weird")

    def test_missing_run_is_a_usage_error(self) -> None:
        with self.assertRaises(UsageError):
            store.read_run(self.cfg, "missing")
        with self.assertRaises(UsageError):
            store.update_run(self.cfg, "missing", status=store.STATUS_PAUSED)

    def test_list_is_newest_first_and_honours_limit(self) -> None:
        self.create("aaa", now="2026-01-01T00:00:01.000+00:00")
        self.create("bbb", now="2026-01-01T00:00:03.000+00:00")
        self.create("ccc", now="2026-01-01T00:00:02.000+00:00")
        rows = store.list_run_summaries(self.cfg, limit=2)
        self.assertEqual([row["run_id"] for row in rows], ["bbb", "ccc"])
        self.assertEqual(rows[0]["status"], store.STATUS_RUNNING)
        self.assertEqual(rows[0]["steps_total"], 1)
        self.assertEqual(rows[0]["steps_completed"], 0)
        all_rows = store.list_run_summaries(self.cfg, limit=20)
        self.assertEqual([row["run_id"] for row in all_rows], ["bbb", "ccc", "aaa"])
        for bad in (0, -1, True, "2"):
            with self.subTest(limit=bad), self.assertRaises(UsageError):
                store.list_run_summaries(self.cfg, limit=bad)

    def test_cancelled_status_is_terminal_for_updates(self) -> None:
        self.create("run-a")
        cancelled = store.update_run(self.cfg, "run-a", status=store.STATUS_CANCELLED)
        self.assertEqual(cancelled["status"], store.STATUS_CANCELLED)
        late = store.update_run(
            self.cfg, "run-a", status=store.STATUS_COMPLETED, completed_steps=["first"]
        )
        self.assertEqual(late["status"], store.STATUS_CANCELLED)
        self.assertEqual(late["completed_steps"], ["first"])

    def test_cancel_marker_survives_a_concurrent_stale_update(self) -> None:
        self.create("run-a")
        store.request_cancel(self.cfg, "run-a")
        self.assertTrue(store.is_cancel_requested(self.cfg, "run-a"))
        # Simulate the executor having read "running" before the cancel was
        # written; its late update must not resurrect the run.
        late = store.update_run(
            self.cfg, "run-a", status=store.STATUS_RUNNING, next_step="first"
        )
        self.assertEqual(late["status"], store.STATUS_CANCELLED)
        self.assertEqual(late["next_step"], "first")
        # A new run that reuses the id starts clean (no inherited cancel).
        store.run_path(self.cfg, "run-a").unlink()
        self.create("run-a")
        self.assertFalse(store.is_cancel_requested(self.cfg, "run-a"))

    def test_create_validates_status_and_does_not_create_state_on_bad_input(self) -> None:
        with self.assertRaises(UsageError):
            self.create("run-a", status="bogus")
        self.assertFalse((self.cfg.state_dir / "flow_runs").exists())


if __name__ == "__main__":
    unittest.main()
