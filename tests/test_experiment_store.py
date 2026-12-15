"""Study/trial lineage and trigger registry contracts for experiment_store."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from vision_cli import experiment_store
from vision_cli.errors import ConflictError, UsageError, ValidationError


class ExperimentStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name) / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # studies
    # ------------------------------------------------------------------
    def test_create_read_list_study(self) -> None:
        study = experiment_store.create_study(
            self.state,
            name="阈值研究",
            task="降低漏检",
            project="demo",
            algorithm="斑点分析工具",
            dataset_fingerprint="dataset-abc",
            environment_fingerprint={"os": "win", "host": "line-1"},
            code_fingerprint="git:deadbeef",
            budget={"max_trials": 10, "max_time_s": 3600},
            tags=["night", "night", "spike"],
            notes="first pass",
        )
        self.assertEqual(study["status"], "active")
        self.assertEqual(study["dataset_fingerprint"], "dataset-abc")
        self.assertEqual(study["budget"]["max_trials"], 10)
        self.assertEqual(study["budget"]["max_seconds"], 3600.0)
        self.assertEqual(study["tags"], ["night", "spike"])
        self.assertTrue(
            (self.state / "experiments" / "studies" / f"{study['id']}.json").is_file()
        )

        reread = experiment_store.read_study(self.state, study["id"])
        self.assertEqual(reread, study)
        listed = experiment_store.list_studies(self.state)
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["studies"][0]["id"], study["id"])

        filtered = experiment_store.list_studies(self.state, tag="spike", project="demo")
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(
            experiment_store.list_studies(self.state, algorithm="other")["count"], 0
        )

    def test_ids_are_path_safe_and_duplicates_never_overwrite(self) -> None:
        for bad in ("", "../x", "a/b", "a\\b", "/abs", "..", ".hidden"):
            with self.assertRaises(UsageError):
                experiment_store.create_study(self.state, name="x", study_id=bad)

        first = experiment_store.create_study(
            self.state, name="x", study_id="study_fixed"
        )
        path = self.state / "experiments" / "studies" / "study_fixed.json"
        original = path.read_text(encoding="utf-8")
        with self.assertRaises(ConflictError):
            experiment_store.create_study(
                self.state, name="other", study_id="study_fixed"
            )
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertEqual(first["id"], "study_fixed")

    def test_update_study_and_corrupt_records_are_not_overwritten(self) -> None:
        study = experiment_store.create_study(self.state, name="x")
        updated = experiment_store.update_study(
            self.state,
            study["id"],
            name="renamed",
            status="completed",
            tags=["final"],
            notes=None,
        )
        self.assertEqual(updated["name"], "renamed")
        self.assertEqual(updated["status"], "completed")
        self.assertIsNone(updated["notes"])
        self.assertNotEqual(updated["updated_at"], study["updated_at"])

        path = self.state / "experiments" / "studies" / f"{study['id']}.json"
        corrupt_text = "{ this is not json"
        path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(ValidationError):
            experiment_store.read_study(self.state, study["id"])
        with self.assertRaises(ValidationError):
            experiment_store.update_study(self.state, study["id"], name="nope")
        self.assertEqual(path.read_text(encoding="utf-8"), corrupt_text)

        listing = experiment_store.list_studies(self.state)
        self.assertEqual(listing["count"], 0)
        self.assertEqual(len(listing["skipped"]), 1)

    # ------------------------------------------------------------------
    # trials and lineage
    # ------------------------------------------------------------------
    def test_trial_crud_and_run_linking(self) -> None:
        study = experiment_store.create_study(self.state, name="s")
        planned = experiment_store.add_trial(
            self.state,
            study["id"],
            params={"threshold": "10"},
            objective={"metric": "score", "goal": "minimize"},
            trial_id="trial_planned",
        )
        self.assertEqual(planned["status"], "planned")
        self.assertIsNone(planned["started_at"])

        running = experiment_store.update_trial(
            self.state, study["id"], planned["id"], status="running"
        )
        self.assertIsNotNone(running["started_at"])
        done = experiment_store.update_trial(
            self.state,
            study["id"],
            planned["id"],
            status="succeeded",
            result={"score": 0.5},
        )
        self.assertIsNotNone(done["finished_at"])
        self.assertEqual(done["result"], {"score": 0.5})

        linked = experiment_store.link_tune_run(
            self.state,
            study["id"],
            "20260101_000000_isolated-tune_abcd",
            trial_id=planned["id"],
            status="succeeded",
        )
        self.assertEqual(linked["run_id"], "20260101_000000_isolated-tune_abcd")
        self.assertEqual(linked["status"], "succeeded")

        created = experiment_store.link_tune_run(
            self.state,
            study["id"],
            "20260102_000000_isolated-tune_efgh",
            params={"threshold": "20"},
        )
        self.assertEqual(created["status"], "succeeded")
        self.assertEqual(
            experiment_store.find_trial_by_run(
                self.state, "20260102_000000_isolated-tune_efgh"
            )["id"],
            created["id"],
        )

        listed = experiment_store.list_trials(self.state, study["id"])
        expected = sorted(
            listed["trials"], key=lambda row: (row["created_at"], row["id"])
        )
        self.assertEqual([row["id"] for row in listed["trials"]], [row["id"] for row in expected])

    def test_terminal_study_rejects_new_trials_unless_allowed(self) -> None:
        study = experiment_store.create_study(self.state, name="s")
        experiment_store.update_study(self.state, study["id"], status="abandoned")
        with self.assertRaises(ValidationError):
            experiment_store.add_trial(self.state, study["id"], params={})
        allowed = experiment_store.add_trial(
            self.state, study["id"], params={}, allow_terminal_study=True
        )
        self.assertEqual(allowed["study_id"], study["id"])

    def test_lineage_summary_reports_depths_dangling_and_cycles(self) -> None:
        study = experiment_store.create_study(self.state, name="s")
        root = experiment_store.add_trial(
            self.state, study["id"], trial_id="trial_root", params={"a": "1"}
        )
        child = experiment_store.add_trial(
            self.state,
            study["id"],
            trial_id="trial_child",
            parent_id=root["id"],
            derived_from=root["id"],
            params={"a": "2"},
        )
        grandchild = experiment_store.add_trial(
            self.state,
            study["id"],
            trial_id="trial_grandchild",
            parent_id=child["id"],
            params={"a": "3"},
        )
        experiment_store.add_trial(
            self.state,
            study["id"],
            trial_id="trial_orphan",
            parent_id="trial_missing",
            params={"a": "4"},
        )

        summary = experiment_store.lineage_summary(self.state, study["id"])
        self.assertEqual(summary["trial_count"], 4)
        self.assertEqual(summary["max_depth"], 2)
        self.assertIn(root["id"], summary["roots"])
        self.assertIn("trial_orphan", summary["roots"])
        self.assertEqual(
            summary["children"][root["id"]], [child["id"]]
        )
        self.assertEqual(
            summary["children"][child["id"]], [grandchild["id"]]
        )
        self.assertEqual(
            summary["dangling_parents"],
            [{"trial_id": "trial_orphan", "parent_id": "trial_missing"}],
        )
        self.assertEqual(summary["derived_from"], {child["id"]: root["id"]})

        # Introduce a cycle: root -> grandchild -> child -> root.
        experiment_store.update_trial(
            self.state, study["id"], root["id"], parent_id=grandchild["id"]
        )
        cyc = experiment_store.lineage_summary(self.state, study["id"])
        self.assertIn(root["id"], cyc["cycles"])

    # ------------------------------------------------------------------
    # triggers
    # ------------------------------------------------------------------
    def test_trigger_dedupe_update_and_latest(self) -> None:
        first = experiment_store.record_trigger(
            self.state,
            kind="retune_trigger",
            project="demo",
            dedupe_key="demo|retune|sample-1",
            summary={"ng_rate": 0.2},
            payload={"window_end_epoch": 100.0},
        )
        duplicate = experiment_store.record_trigger(
            self.state,
            kind="retune_trigger",
            project="demo",
            dedupe_key="demo|retune|sample-1",
            summary={"ng_rate": 0.2},
        )
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], first["id"])

        other = experiment_store.record_trigger(
            self.state,
            kind="dataset_refresh_trigger",
            project="demo",
            dedupe_key="demo|dataset|1",
        )
        self.assertNotEqual(other["id"], first["id"])
        self.assertEqual(experiment_store.list_triggers(self.state)["total"], 2)

        updated = experiment_store.update_trigger(
            self.state,
            first["id"],
            status="enqueued",
            enqueue_result={"job_id": "job-1"},
        )
        self.assertEqual(updated["status"], "enqueued")
        self.assertEqual(updated["enqueue_result"]["job_id"], "job-1")
        latest = experiment_store.latest_trigger(
            self.state, kind="retune_trigger", project="demo"
        )
        self.assertEqual(latest["id"], first["id"])

        with self.assertRaises(UsageError):
            experiment_store.record_trigger(self.state, kind="unknown")

    # ------------------------------------------------------------------
    # retention
    # ------------------------------------------------------------------
    def test_sweep_protects_active_and_is_preview_by_default(self) -> None:
        active = experiment_store.create_study(
            self.state, name="active", study_id="study_active"
        )
        old_a = experiment_store.create_study(
            self.state, name="old-a", study_id="study_old_a"
        )
        old_b = experiment_store.create_study(
            self.state, name="old-b", study_id="study_old_b"
        )
        experiment_store.add_trial(
            self.state, old_a["id"], params={"x": "1"}
        )
        experiment_store.update_study(self.state, old_a["id"], status="completed")
        experiment_store.update_study(self.state, old_b["id"], status="archived")

        future = time.time() + 100 * 86400
        preview = experiment_store.sweep_studies(
            self.state, older_than_days=30, keep=0, apply=False, now=future
        )
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["effect_tier"], "previewed")
        self.assertIn(active["id"], preview["protected_active"])
        self.assertEqual(
            sorted(preview["removed_studies"]), [old_a["id"], old_b["id"]]
        )
        self.assertTrue(
            (self.state / "experiments" / "studies" / f"{old_a['id']}.json").is_file()
        )

        kept = experiment_store.sweep_studies(
            self.state, older_than_days=30, keep=1, apply=True, now=future
        )
        self.assertTrue(kept["applied"])
        self.assertEqual(kept["effect_tier"], "applied_to_disk")
        self.assertEqual(len(kept["removed_studies"]), 1)
        self.assertTrue(
            (self.state / "experiments" / "studies" / f"{active['id']}.json").is_file()
        )
        remaining = experiment_store.list_studies(self.state)["studies"]
        remaining_ids = {row["id"] for row in remaining}
        self.assertIn(active["id"], remaining_ids)
        self.assertEqual(
            remaining_ids - {active["id"]}, set(kept["kept_studies"])
        )
        removed_id = kept["removed_studies"][0]
        self.assertFalse(
            (self.state / "experiments" / "trials" / removed_id).exists()
        )

    def test_sweep_never_deletes_corrupt_or_active_records(self) -> None:
        study = experiment_store.create_study(
            self.state, name="active", study_id="study_keep"
        )
        corrupt_path = (
            self.state / "experiments" / "studies" / "study_corrupt.json"
        )
        corrupt_path.parent.mkdir(parents=True, exist_ok=True)
        corrupt_path.write_text("{oops", encoding="utf-8")
        future = time.time() + 100 * 86400
        result = experiment_store.sweep_studies(
            self.state, older_than_days=0, apply=True, now=future
        )
        self.assertIn(study["id"], result["protected_active"])
        self.assertTrue(
            (self.state / "experiments" / "studies" / "study_keep.json").is_file()
        )
        self.assertTrue(corrupt_path.is_file())
        self.assertTrue(any(row["id"] == "study_corrupt" for row in result["skipped"]))


if __name__ == "__main__":
    unittest.main()
