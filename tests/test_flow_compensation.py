"""Declarative cross-domain compensation for ``flow``; no host/runtime required."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow
from vision_cli.envelope import CommandResult
from vision_cli.errors import ValidationError


def _history_stub() -> types.ModuleType:
    history = types.ModuleType("vision_cli.history_store")
    history.new_trace_id = lambda: "trace-test"
    history.record_event = lambda *a, **k: None
    history.estimate_json_bytes = lambda *a, **k: 0
    return history


class FlowCompensationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[str] = []
        self.parser = argparse.ArgumentParser()
        domains = self.parser.add_subparsers(dest="domain", required=True)
        probe = domains.add_parser("probe")
        probe.add_argument("name")
        probe.add_argument("--fail", action="store_true")
        probe.set_defaults(op="probe.run", handler=self._handler)

    def _handler(self, args: argparse.Namespace) -> CommandResult:
        self.calls.append(args.name)
        if getattr(args, "fail", False):
            return CommandResult(
                data={"name": args.name},
                returncode=3,
                phase="runtime",
                error=f"probe failed: {args.name}",
            )
        return CommandResult(data={"name": args.name})

    @staticmethod
    def _cfg(root: Path) -> RuntimeConfig:
        return RuntimeConfig.load(
            bin_dir=root / "bin",
            project_dir=root / "projects",
            state_dir=root / "state",
        )

    def _run_on_cfg(self, cfg: RuntimeConfig, spec: dict, **kwargs) -> CommandResult:
        with patch.dict(sys.modules, {"vision_cli.history_store": _history_stub()}), patch(
            "vision_cli.cli.build_parser", return_value=self.parser
        ):
            return flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)

    def _run(self, spec: dict, **kwargs) -> CommandResult:
        with tempfile.TemporaryDirectory() as tmp:
            return self._run_on_cfg(self._cfg(Path(tmp)), spec, **kwargs)

    # ---- execution semantics ----

    def test_success_does_not_run_compensation(self) -> None:
        spec = {
            "steps": [
                {"id": "a", "args": ["probe", "a"], "compensate": [{"id": "undo_a", "args": ["probe", "undo_a"]}]},
                {"id": "b", "args": ["probe", "b"]},
            ]
        }
        result = self._run(spec)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.calls, ["a", "b"])
        self.assertNotIn("compensation_results", result.data)
        self.assertNotIn("compensation_errors", result.data)
        self.assertFalse(result.data.get("compensation_executed", False))

    def test_failure_runs_compensations_in_reverse_step_order(self) -> None:
        spec = {
            "steps": [
                {"id": "a", "args": ["probe", "a"], "compensate": [{"id": "undo_a", "args": ["probe", "undo_a"]}]},
                {"id": "b", "args": ["probe", "b"], "compensate": [{"id": "undo_b", "args": ["probe", "undo_b"]}]},
                {"id": "fail", "args": ["probe", "fail", "--fail"],
                 "compensate": [{"id": "undo_fail", "args": ["probe", "undo_fail"]}]},
            ]
        }
        result = self._run(spec)
        self.assertEqual(result.returncode, 3)
        self.assertIn("probe failed: fail", result.error)
        # The failing step's own compensation does not run: it never completed.
        self.assertEqual(self.calls, ["a", "b", "fail", "undo_b", "undo_a"])
        self.assertEqual([row["id"] for row in result.data["compensation_results"]], ["undo_b", "undo_a"])
        self.assertEqual([row["for_step"] for row in result.data["compensation_results"]], ["b", "a"])
        self.assertTrue(all(row["compensation"] for row in result.data["compensation_results"]))
        self.assertEqual(result.data["compensation_errors"], [])

    def test_compensation_failure_never_hides_original_error_and_is_best_effort(self) -> None:
        spec = {
            "steps": [
                {"id": "a", "args": ["probe", "a"],
                 "compensate": [
                     {"id": "bad_undo", "args": ["probe", "bad_undo", "--fail"]},
                     {"id": "good_undo", "args": ["probe", "good_undo"]},
                 ]},
                {"id": "fail", "args": ["probe", "fail", "--fail"]},
            ]
        }
        result = self._run(spec)
        # Envelope/error still describe the original step failure.
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.error, "步骤 'fail' (probe.run) 失败: probe failed: fail")
        self.assertIn("probe failed: fail", result.text)
        # Default is best-effort: the later compensation still ran.
        self.assertEqual(self.calls, ["a", "fail", "bad_undo", "good_undo"])
        self.assertEqual(len(result.data["compensation_errors"]), 1)
        error = result.data["compensation_errors"][0]
        self.assertEqual(error["id"], "bad_undo")
        self.assertEqual(error["for_step"], "a")
        self.assertIn("probe failed: bad_undo", error["error"])
        self.assertEqual(result.data["compensation_failed"], 1)

    def test_compensation_stop_on_error_can_stop_remaining_compensations(self) -> None:
        spec = {
            "compensation_stop_on_error": True,
            "steps": [
                {"id": "a", "args": ["probe", "a"],
                 "compensate": [
                     {"id": "bad_undo", "args": ["probe", "bad_undo", "--fail"]},
                     {"id": "never", "args": ["probe", "never"]},
                 ]},
                {"id": "fail", "args": ["probe", "fail", "--fail"]},
            ],
        }
        result = self._run(spec)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.calls, ["a", "fail", "bad_undo"])
        self.assertEqual(len(result.data["compensation_errors"]), 1)

    def test_no_compensation_keeps_legacy_behavior(self) -> None:
        spec = {"steps": [{"id": "a", "args": ["probe", "a"]}, {"id": "fail", "args": ["probe", "fail", "--fail"]}]}
        result = self._run(spec)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.calls, ["a", "fail"])
        for key in ("compensation_executed", "compensation_results", "compensation_errors", "compensation_failed"):
            self.assertNotIn(key, result.data)

    # ---- --problems-only compaction ----

    def test_problems_only_includes_compensation_failures(self) -> None:
        spec = {
            "steps": [
                {"id": "a", "args": ["probe", "a"],
                 "compensate": [{"id": "bad_undo", "args": ["probe", "bad_undo", "--fail"]}]},
                {"id": "fail", "args": ["probe", "fail", "--fail"]},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            result = self._run_on_cfg(cfg, spec, problems_only=True)
            run_id = result.data["run_id"]
            inspected = flow.flow_inspect(cfg, run_id, problems_only=True)

        self.assertEqual(result.returncode, 3)
        self.assertIn("probe failed: fail", result.error)
        failed = {step["id"]: step for step in result.data["failed_steps"]}
        self.assertEqual(set(failed), {"fail", "bad_undo"})
        self.assertTrue(failed["bad_undo"]["compensation"])
        self.assertEqual(failed["bad_undo"]["for_step"], "a")
        self.assertEqual([step["id"] for step in result.data["compensation_failures"]], ["bad_undo"])
        self.assertEqual(result.data["problems"]["total"], 2)
        self.assertIn("compensation for a", result.text)
        self.assertNotIn("results", result.data)

        # Persisted record and inspect --problems-only retain the same facts.
        self.assertEqual({step["id"] for step in inspected.data["failed_steps"]}, {"fail", "bad_undo"})
        self.assertEqual(inspected.data["compensation_failures"][0]["for_step"], "a")
        self.assertEqual(inspected.text.count("\n") + 1, 3)

    def test_problems_only_without_compensation_keeps_legacy_shape(self) -> None:
        spec = {"steps": [{"id": "a", "args": ["probe", "a"]}, {"id": "fail", "args": ["probe", "fail", "--fail"]}]}
        result = self._run(spec, problems_only=True)
        self.assertEqual([step["id"] for step in result.data["failed_steps"]], ["fail"])
        self.assertNotIn("compensation_failures", result.data)
        self.assertEqual(len(result.text.splitlines()), 2)

    def test_resume_failure_compensates_previously_completed_steps(self) -> None:
        from vision_cli import flow_run_store

        spec = {
            "steps": [
                {"id": "first", "args": ["probe", "first"],
                 "compensate": [{"id": "undo_first", "args": ["probe", "undo_first"]}]},
                {"id": "fail", "args": ["probe", "fail", "--fail"]},
            ]
        }
        first_result = {
            "id": "first", "op": "probe.run", "ok": True, "returncode": 0,
            "phase": "ok", "data": {"name": "first"}, "error": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            flow_run_store.create_run(
                cfg, run_id="resume-comp", source="inline", vars_map={},
                spec=spec, step_ids=["first", "fail"],
                status=flow_run_store.STATUS_PAUSED, next_step="fail",
            )
            flow_run_store.update_run(
                cfg, "resume-comp",
                status=flow_run_store.STATUS_PAUSED,
                completed_steps=["first"],
                step_results={"first": first_result},
                result_rows={"first": {k: first_result[k] for k in ("id", "op", "ok", "returncode")}},
                finally_executed=False,
                on_error_executed=False,
            )
            with patch.dict(sys.modules, {"vision_cli.history_store": _history_stub()}), patch(
                "vision_cli.cli.build_parser", return_value=self.parser
            ):
                result = flow.flow_resume(cfg, "resume-comp")

            self.assertEqual(result.returncode, 3)
            self.assertEqual(self.calls, ["fail", "undo_first"])
            self.assertEqual(result.data["compensation_results"][0]["for_step"], "first")
            record = flow.flow_inspect(cfg, "resume-comp").data
            self.assertTrue(record["compensation_executed"])
            self.assertEqual(record["compensation_results"][0]["id"], "undo_first")
            self.assertEqual(record["compensation_errors"], [])

    # ---- validation ----

    def test_invalid_compensation_declarations_are_rejected(self) -> None:
        cases = [
            # Not a list / empty list.
            {"steps": [{"sleep_ms": 0, "compensate": {}}]},
            {"steps": [{"sleep_ms": 0, "compensate": []}]},
            # Recursive compensation.
            {"steps": [{"sleep_ms": 0, "compensate": [{"sleep_ms": 0, "compensate": [{"sleep_ms": 0}]}]}]},
            # Compensation outside the top-level steps block.
            {"steps": [{"sleep_ms": 0}], "on_error": [{"sleep_ms": 0, "compensate": [{"sleep_ms": 0}]}]},
            {"steps": [{"sleep_ms": 0}], "finally": [{"sleep_ms": 0, "compensate": [{"sleep_ms": 0}]}]},
            # Nested inside a loop body.
            {"steps": [{"repeat": 2, "steps": [{"sleep_ms": 0, "compensate": [{"sleep_ms": 0}]}]}]},
            # Malformed policy flag.
            {"compensation_stop_on_error": "yes", "steps": [{"sleep_ms": 0}]},
        ]
        for spec in cases:
            with self.subTest(spec=spec), self.assertRaises(ValidationError):
                flow._validate_spec_structure(spec)

    def test_valid_compensation_passes_structure_validation(self) -> None:
        spec = {
            "compensation_stop_on_error": False,
            "steps": [
                {"id": "a", "sleep_ms": 0, "compensate": [{"id": "undo_a", "sleep_ms": 0}]},
            ],
        }
        flow._validate_spec_structure(spec)  # does not raise

    def test_failing_compensation_does_not_change_envelope_returncode(self) -> None:
        # Explicitly assert the original returncode/phase survive even when the
        # compensation fails with a different returncode.
        spec = {
            "steps": [
                {"id": "a", "args": ["probe", "a"],
                 "compensate": [{"id": "bad_undo", "args": ["probe", "bad_undo", "--fail"]}]},
                {"id": "fail", "args": ["probe", "fail", "--fail"]},
            ]
        }
        result = self._run(spec)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.phase, "runtime")
        self.assertIn("fail", result.error)


if __name__ == "__main__":
    unittest.main()
