"""``flow --problems-only`` compaction checks; no host/native runtime is required."""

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

from vision_cli import flow_run_store
from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow
from vision_cli.errors import ValidationError


SUCCESS_DATA = {"payload": "success-data"}


def _history_stub() -> types.ModuleType:
    history = types.ModuleType("vision_cli.history_store")
    history.new_trace_id = lambda: "trace-test"
    history.record_event = lambda *a, **k: None
    history.estimate_json_bytes = lambda *a, **k: 0
    return history


def _fake_execute_step(cfg, parser, step, default_id, ctx, *, verbose, trace_id=None):
    """One successful step (with data) and one failed step."""
    sid = str(step.get("id") or default_id)
    if sid == "bad":
        row = {
            "id": sid,
            "op": "flow.assert",
            "ok": False,
            "returncode": 4,
            "phase": "validation",
            "error": "断言未通过: false",
            "duration_ms": 1.0,
        }
        ctx["steps"][sid] = {**row, "data": {}, "error": row["error"]}
        return row
    row = {
        "id": sid,
        "op": "flow.sleep",
        "ok": True,
        "returncode": 0,
        "duration_ms": 1.0,
        "data": dict(SUCCESS_DATA),
    }
    ctx["steps"][sid] = {
        "id": sid,
        "op": "flow.sleep",
        "ok": True,
        "returncode": 0,
        "phase": "ok",
        "data": dict(SUCCESS_DATA),
        "error": None,
    }
    return row


SPEC = {
    "steps": [
        {"id": "ok", "sleep_ms": 0},
        {"id": "bad", "assert": "false"},
    ]
}


class FlowProblemsOnlyTests(unittest.TestCase):
    def _run(self, spec, **kwargs):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            sys.modules, {"vision_cli.history_store": _history_stub()}
        ), patch.object(flow, "_execute_step", side_effect=_fake_execute_step), patch(
            "vision_cli.cli.build_parser", return_value=argparse.ArgumentParser()
        ):
            cfg = RuntimeConfig.load(
                bin_dir=Path(tmp) / "bin",
                project_dir=Path(tmp) / "projects",
                state_dir=Path(tmp) / "state",
            )
            return flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)

    def test_default_mode_keeps_full_results(self) -> None:
        result = self._run(SPEC)
        self.assertEqual(result.returncode, 4)
        self.assertEqual([row["id"] for row in result.data["results"]], ["ok", "bad"])
        self.assertEqual(result.data["results"][0]["data"], SUCCESS_DATA)
        self.assertEqual(result.data["results"][1]["phase"], "validation")
        self.assertIn("plan_summary", result.data)
        self.assertIsNotNone(result.data["plan_summary"])

    def test_problems_only_omits_success_payload_and_lists_failures(self) -> None:
        result = self._run(SPEC, problems_only=True)
        data = result.data

        # Envelope fields stay unchanged.
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.phase, "validation")
        self.assertIn("bad", result.error)

        self.assertEqual(data["run_id"], result.data["run_id"])
        self.assertEqual(data["status"], flow_run_store.STATUS_FAILED)
        self.assertFalse(data["ok"])
        self.assertEqual(data["returncode"], 4)
        self.assertEqual(data["steps_total"], 2)
        self.assertEqual(data["executed_steps"], 2)

        self.assertEqual(len(data["failed_steps"]), 1)
        step = data["failed_steps"][0]
        self.assertEqual(step["id"], "bad")
        self.assertEqual(step["operation"], "flow.assert")
        self.assertEqual(step["phase"], "validation")
        self.assertEqual(step["returncode"], 4)
        self.assertIn("断言未通过", step["error"])

        self.assertEqual(data["problems"]["total"], 1)
        self.assertEqual(data["problems"]["shown"], 1)
        self.assertEqual(len(data["problems"]["messages"]), 1)
        self.assertIn("bad", data["problems"]["messages"][0])

        # Successful data, full results and the verbose plan summary are gone.
        self.assertNotIn("results", data)
        self.assertNotIn("plan_summary", data)
        self.assertNotIn("success-data", json.dumps(data, ensure_ascii=False))

        # Text is one summary line plus failed step lines only.
        text_lines = result.text.splitlines()
        self.assertEqual(len(text_lines), 2)
        self.assertIn("flow status=failed", text_lines[0])
        self.assertIn("problems=1", text_lines[0])
        self.assertIn("- bad (flow.assert)", text_lines[1])
        self.assertNotIn("success-data", result.text)

    def test_problems_only_reports_static_plan_error(self) -> None:
        spec = {"steps": [{"id": "ok", "sleep_ms": 0}]}
        with patch.object(flow, "plan_flow_spec", side_effect=ValidationError("plan boom")):
            result = self._run(spec, problems_only=True)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.data["ok"])
        self.assertEqual(result.data["status"], flow_run_store.STATUS_COMPLETED)
        self.assertIn("plan boom", result.data["plan_error"])
        self.assertNotIn("plan_summary", result.data)
        self.assertNotIn("results", result.data)
        self.assertEqual(len(result.text.splitlines()), 1)
        self.assertIn("plan_error=", result.text)

    def test_inspect_problems_only_compacts_persisted_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(
                bin_dir=Path(tmp) / "bin",
                project_dir=Path(tmp) / "projects",
                state_dir=Path(tmp) / "state",
            )
            flow_run_store.create_run(
                cfg,
                run_id="run-prob",
                source="inline",
                vars_map={},
                spec=SPEC,
                step_ids=["ok", "bad"],
                status=flow_run_store.STATUS_RUNNING,
            )
            flow_run_store.update_run(
                cfg,
                "run-prob",
                status=flow_run_store.STATUS_FAILED,
                completed_steps=["ok", "bad"],
                result_rows={
                    "ok": {
                        "id": "ok", "op": "flow.sleep", "ok": True,
                        "returncode": 0, "data": dict(SUCCESS_DATA),
                    },
                    "bad": {
                        "id": "bad", "op": "flow.assert", "ok": False,
                        "returncode": 4, "phase": "validation",
                        "error": "断言未通过: false",
                    },
                },
                first_fail={
                    "id": "bad", "op": "flow.assert", "ok": False,
                    "returncode": 4, "phase": "validation",
                    "error": "断言未通过: false",
                },
            )

            full = flow.flow_inspect(cfg, "run-prob")
            self.assertIn("result_rows", full.data)

            compact = flow.flow_inspect(cfg, "run-prob", problems_only=True)
            data = compact.data
            self.assertEqual(data["run_id"], "run-prob")
            self.assertEqual(data["status"], flow_run_store.STATUS_FAILED)
            self.assertFalse(data["ok"])
            self.assertEqual(data["returncode"], 4)
            self.assertEqual(data["executed_steps"], 2)
            self.assertEqual([s["id"] for s in data["failed_steps"]], ["bad"])
            self.assertNotIn("result_rows", data)
            self.assertNotIn("success-data", json.dumps(data, ensure_ascii=False))
            self.assertEqual(len(compact.text.splitlines()), 2)

    def test_parser_accepts_flag_and_alias(self) -> None:
        from vision_cli import cli

        parser = cli.build_parser()
        for flag in ("--problems-only", "--errors-only"):
            with self.subTest(flag=flag):
                run_args = parser.parse_args(["flow", "run", "--spec-json", "{}", flag])
                self.assertTrue(run_args.problems_only)
                inspect_args = parser.parse_args(["flow", "inspect", "run-x", flag])
                self.assertTrue(inspect_args.problems_only)
        self.assertFalse(parser.parse_args(["flow", "run", "--spec-json", "{}"]).problems_only)


if __name__ == "__main__":
    unittest.main()
