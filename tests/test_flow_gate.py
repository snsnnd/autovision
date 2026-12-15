"""Optional ``flow`` gate primitive: validation, planning, execution and records."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import cli, flow_run_store
from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow
from vision_cli.errors import ValidationError


def _cfg(root: Path) -> RuntimeConfig:
    (root / "projects").mkdir(exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    return RuntimeConfig.load(project_dir=root / "projects", state_dir=root / "state")


def _run(cfg: RuntimeConfig, spec: dict, **kwargs):
    return flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)


class FlowGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = _cfg(Path(self._tmp.name))
        self.parser = cli.build_parser()
        self.operations = flow._flow_operation_metadata()

    def plan(self, spec: dict) -> dict:
        return flow.plan_flow_spec(spec, parser=self.parser, operations=self.operations)

    def test_gate_true_result_and_run_record(self) -> None:
        spec = {
            "vars": {"value": 5},
            "steps": [
                {
                    "id": "gate_true",
                    "gate": {"from": "${vars.value}", "op": ">=", "value": 5},
                    "expose": True,
                }
            ],
        }
        result = _run(self.cfg, spec)
        self.assertEqual(result.returncode, 0)
        row = result.data["results"][0]
        self.assertEqual(row["op"], "flow.gate")
        self.assertTrue(row["data"]["passed"])

        record = flow_run_store.read_run(self.cfg, result.data["run_id"])
        self.assertEqual(record["status"], flow_run_store.STATUS_COMPLETED)
        self.assertTrue(record["step_results"]["gate_true"]["data"]["passed"])
        self.assertEqual(record["result_rows"]["gate_true"]["op"], "flow.gate")

    def test_gate_false_stops_and_problems_only_reports_it(self) -> None:
        spec = {
            "vars": {"value": 5},
            "steps": [
                {
                    "id": "gate_false",
                    "gate": {"from": "${vars.value}", "op": ">", "value": 5},
                    "failure": "value too small",
                }
            ],
        }
        result = _run(self.cfg, spec)
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.phase, "validation")
        self.assertIn("value too small", result.error)

        compact = _run(self.cfg, spec, problems_only=True)
        self.assertEqual(compact.data["failed_steps"][0]["operation"], "flow.gate")
        self.assertIn("value too small", compact.data["failed_steps"][0]["error"])

    def test_gate_on_fail_continue_is_advisory(self) -> None:
        spec = {
            "steps": [
                {
                    "id": "advisory",
                    "gate": {"all": [{"from": 1, "op": "==", "value": 2}]},
                    "on_fail": "continue",
                    "failure": "warn only",
                    "expose": True,
                }
            ]
        }
        result = _run(self.cfg, spec)
        self.assertEqual(result.returncode, 0)
        data = result.data["results"][0]["data"]
        self.assertFalse(data["passed"])
        self.assertTrue(data["advisory"])
        self.assertEqual(data["failure"], "warn only")

    def test_gate_any_all_contains_exists(self) -> None:
        spec = {
            "vars": {"n": 3, "items": ["a", "b"]},
            "steps": [
                {
                    "id": "any_ok",
                    "gate": {
                        "any": [
                            {"from": "${vars.n}", "op": "<", "value": 0},
                            {"from": "${vars.n}", "op": "==", "value": 3},
                        ]
                    },
                    "expose": True,
                },
                {
                    "id": "all_ok",
                    "gate": {
                        "all": [
                            {"from": "${vars.n}", "op": ">=", "value": 3},
                            {"from": "${vars.items}", "op": "contains", "value": "b"},
                        ]
                    },
                    "expose": True,
                },
                {
                    "id": "not_exists",
                    "gate": {"from": "${vars.missing}", "op": "not_exists"},
                    "expose": True,
                },
                {
                    "id": "exists",
                    "gate": {"from": "${vars.n}", "op": "exists"},
                    "expose": True,
                },
            ],
        }
        result = _run(self.cfg, spec)
        self.assertEqual(result.returncode, 0)
        rows = {row["id"]: row for row in result.data["results"]}
        for sid in ("any_ok", "all_ok", "not_exists", "exists"):
            self.assertTrue(rows[sid]["data"]["passed"], sid)

    def test_gate_plan_static_and_deferred_results(self) -> None:
        spec = {
            "vars": {"value": 5},
            "steps": [
                {"id": "wait", "sleep_ms": 0},
                {
                    "id": "gate_static",
                    "gate": {"from": "${vars.value}", "op": "==", "value": 5},
                },
                {
                    "id": "gate_runtime",
                    "gate": {"from": "${steps.wait.ok}", "op": "==", "value": True},
                },
            ],
        }
        plan = self.plan(spec)
        self.assertTrue(plan["valid"])
        by_id = {row["id"]: row for row in plan["steps"]}
        self.assertEqual(by_id["gate_static"]["operation"], "flow.gate")
        self.assertTrue(by_id["gate_static"]["gate"]["result"])
        self.assertIsNone(by_id["gate_runtime"]["gate"]["result"])
        self.assertIn("wait", by_id["gate_runtime"]["dependencies"])

    def test_gate_validation_rejects_invalid_shapes(self) -> None:
        cases = [
            {"steps": [{"gate": {"from": 1, "op": "~", "value": 1}}]},
            {"steps": [{"gate": {"all": []}}]},
            {"steps": [{"gate": {"all": [{"from": 1, "op": "==", "value": 1}], "any": []}}]},
            {"steps": [{"gate": {"from": 1, "op": "=="}}]},
            {"steps": [{"gate": {"from": 1, "op": "exists"}, "args": ["project", "list"]}]},
            {"steps": [{"gate": {"from": 1, "op": "==", "value": 1}, "on_fail": "maybe"}]},
        ]
        for spec in cases:
            with self.subTest(spec=spec), self.assertRaises(ValidationError):
                self.plan(spec)

    def test_gate_allowed_in_finally_and_compensation(self) -> None:
        spec = {
            "steps": [
                {
                    "id": "wait",
                    "sleep_ms": 0,
                    "compensate": [
                        {"id": "comp_gate", "gate": {"from": 1, "op": "==", "value": 1}}
                    ],
                }
            ],
            "finally": [{"id": "fin_gate", "gate": {"from": 1, "op": "exists"}}],
        }
        plan = self.plan(spec)
        operations = {row["id"]: row["operation"] for row in plan["steps"]}
        self.assertEqual(operations["fin_gate"], "flow.gate")
        # Compensation blocks are structurally validated but not expanded.
        self.assertNotIn("comp_gate", operations)


if __name__ == "__main__":
    unittest.main()
