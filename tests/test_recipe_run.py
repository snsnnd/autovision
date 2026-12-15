"""Recipe export/run compatibility, flow-spec validity and preview semantics."""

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

from vision_cli import cli, flow_run_store
from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow, onboard
from vision_cli.envelope import CommandResult
from vision_cli.errors import UsageError


def _cfg(root: Path) -> RuntimeConfig:
    (root / "bin").mkdir(exist_ok=True)
    (root / "projects").mkdir(exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    return RuntimeConfig.load(
        bin_dir=root / "bin",
        project_dir=root / "projects",
        state_dir=root / "state",
    )


def _step_args(spec: dict) -> list[list]:
    args: list[list] = []

    def visit(items):
        for step in items or ():
            if isinstance(step.get("args"), list):
                args.append(step["args"])
            visit(step.get("steps"))

    visit(spec.get("steps"))
    return args


class RecipeFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg = _cfg(self.root)
        self.parser = cli.build_parser()
        self.operations = flow._flow_operation_metadata()

    def test_default_recipe_output_is_backward_compatible(self) -> None:
        result = onboard.recipe(self.cfg, "build", project="Demo")
        original = onboard._build_recipes("Demo")["build"]
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("flow", result.data)
        self.assertNotIn("export", result.data)
        for key in ("summary", "when", "steps", "skill_topic"):
            self.assertEqual(result.data[key], original[key], key)
        self.assertEqual(result.data["task"], "build")
        self.assertEqual(result.data["hard_rules"], onboard.HARD_RULES)
        self.assertTrue(result.text.startswith("[build]"))
        self.assertIn("适用场景:", result.text)
        self.assertIn("推荐步骤:", result.text)
        self.assertIn("python -m vision_cli project validate Demo", result.text)

    def test_every_task_flow_spec_is_valid_and_preview_safe(self) -> None:
        for task in onboard.VALID_TASKS:
            with self.subTest(task=task):
                result = onboard.recipe(self.cfg, task, project="Demo", flow=True)
                spec = result.data["flow"]
                self.assertEqual(spec["vars"].get("project", "Demo"), "Demo")
                self.assertNotIn(onboard._APPLY_ARG, json.dumps(spec))
                self.assertNotIn(onboard._REQUIRE_APPLY, json.dumps(spec))
                for args in _step_args(spec):
                    self.assertNotIn("--apply", args)

                plan = flow.plan_flow_spec(
                    spec, parser=self.parser, operations=self.operations
                )
                self.assertTrue(plan["valid"])
                validation = flow.validate_flow_spec(
                    spec, parser=self.parser, operations=self.operations
                )
                self.assertTrue(validation["valid"])

    def test_run_without_apply_is_preview_only(self) -> None:
        stub = CommandResult(data={"run_id": "stub"}, text="stub")
        with patch("vision_cli.domains.flow.flow_run", return_value=stub) as run_mock:
            result = onboard.recipe(
                self.cfg,
                "build",
                project="Demo",
                run=True,
                vars_list=["blueprint=bp.json"],
                strict_plan=True,
                problems_only=True,
            )
        kwargs = run_mock.call_args.kwargs
        self.assertTrue(kwargs["strict_plan"])
        self.assertTrue(kwargs["problems_only"])
        spec = json.loads(kwargs["spec_json"])
        self.assertEqual(spec["vars"]["blueprint"], "bp.json")
        blueprint = next(step for step in spec["steps"] if step["id"] == "blueprint")
        self.assertNotIn("--apply", blueprint["args"])
        self.assertEqual(result.data["recipe"], "build")
        # --problems-only keeps the compact failure-only contract; no full spec.
        self.assertNotIn("flow", result.data)

    def test_apply_injects_flag_and_only_then_enables_gated_steps(self) -> None:
        stub = CommandResult(data={"run_id": "stub"}, text="stub")
        with patch("vision_cli.domains.flow.flow_run", return_value=stub) as run_mock:
            onboard.recipe(self.cfg, "build", project="Demo", run=True, apply=True)
        spec = json.loads(run_mock.call_args.kwargs["spec_json"])
        blueprint = next(step for step in spec["steps"] if step["id"] == "blueprint")
        self.assertIn("--apply", blueprint["args"])
        self.assertEqual(blueprint["args"][-1], "--json")

        with patch("vision_cli.domains.flow.flow_run", return_value=stub) as run_mock:
            onboard.recipe(self.cfg, "collect", project="Demo", run=True)
        preview = json.loads(run_mock.call_args.kwargs["spec_json"])
        self.assertNotIn("start", [step["id"] for step in preview["steps"]])

        with patch("vision_cli.domains.flow.flow_run", return_value=stub) as run_mock:
            onboard.recipe(self.cfg, "collect", project="Demo", run=True, apply=True)
        applied = json.loads(run_mock.call_args.kwargs["spec_json"])
        self.assertIn("start", [step["id"] for step in applied["steps"]])

    def test_export_is_atomic_and_round_trips_spec(self) -> None:
        out = self.root / "exports" / "build.json"
        result = onboard.recipe(
            self.cfg,
            "build",
            project="Demo",
            export=str(out),
            vars_list=["blueprint=bp.json"],
        )
        self.assertTrue(result.data["export"]["applied"])
        self.assertEqual(result.data["export"]["path"], str(out))
        exported = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(exported, result.data["flow"])
        self.assertEqual(exported["vars"]["blueprint"], "bp.json")
        self.assertFalse([p for p in out.parent.iterdir() if p.name.endswith(".tmp")])
        flow.plan_flow_spec(exported, parser=self.parser, operations=self.operations)

    def test_export_refuses_bin_dir(self) -> None:
        with self.assertRaises(UsageError):
            onboard.recipe(
                self.cfg,
                "build",
                export=str(self.root / "bin" / "recipe.json"),
            )

    def test_flow_without_project_skips_project_steps_but_text_is_unchanged(self) -> None:
        # Flow vars default to empty (not the literal <工程名>) so a preview run
        # skips project-dependent steps; the human text keeps its old placeholder.
        spec = onboard._build_flow_spec("build", None)
        self.assertEqual(spec["vars"]["project"], "")
        validate = next(step for step in spec["steps"] if step["id"] == "validate")
        self.assertFalse(flow._eval_when(validate["when"], {"vars": spec["vars"], "steps": {}}))

        text = onboard.recipe(self.cfg, "build")
        self.assertIn("<工程名>", text.text)

    def test_run_persists_a_flow_run_record(self) -> None:
        trivial = {
            "description": "test",
            "vars": {"value": 1},
            "steps": [
                {
                    "id": "gate",
                    "gate": {"from": "${vars.value}", "op": "==", "value": 1},
                }
            ],
        }
        with patch.object(onboard, "_build_flow_recipes", return_value={"build": trivial}):
            result = onboard.recipe(self.cfg, "build", project="Demo", run=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.data["flow"]["vars"]["value"], 1)
        record = flow_run_store.read_run(self.cfg, result.data["run_id"])
        self.assertEqual(record["status"], flow_run_store.STATUS_COMPLETED)
        self.assertEqual(record["step_results"]["gate"]["op"], "flow.gate")
        self.assertTrue(record["step_results"]["gate"]["data"]["passed"])


if __name__ == "__main__":
    unittest.main()
