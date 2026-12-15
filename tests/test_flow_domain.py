"""Offline Flow planning checks; no installed host/native runtime is required."""

from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import flow_run_store
from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow
from vision_cli.envelope import CommandResult
from vision_cli.errors import UsageError, ValidationError


class FlowPlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.handler = Mock(return_value=CommandResult(data={"value": 7}))
        self.parser = argparse.ArgumentParser()
        domains = self.parser.add_subparsers(dest="domain", required=True)
        project = domains.add_parser("project").add_subparsers(dest="action", required=True)
        read = project.add_parser("info")
        read.add_argument("project")
        read.set_defaults(op="project.info", handler=self.handler)
        write = project.add_parser("set")
        write.add_argument("project")
        write.add_argument("--value", type=int, required=True)
        write.add_argument("--mode", choices=["a", "b"], default="a")
        write.add_argument("--apply", action="store_true")
        write.set_defaults(op="project.set", handler=self.handler)
        for domain, actions in {"host": ["start", "stop"], "attr": ["set", "checkpoint", "rollback"], "flow": ["run"], "daemon": ["start"]}.items():
            sub = domains.add_parser(domain).add_subparsers(dest="action", required=True)
            for action in actions:
                p = sub.add_parser(action)
                p.set_defaults(op=f"{domain}.{action}", handler=self.handler)
        self.operations = {
            "project.info": self.meta(),
            "project.set": self.meta(True, "applied_to_disk", ["project.write"], supports_apply=True, side_effects=["project_files"]),
            "host.start": self.meta(True, "applied_to_host_runtime", ["host.control"], side_effects=["host_lifecycle"]),
            "host.stop": self.meta(True, "applied_to_host_runtime", ["host.control"], side_effects=["host_lifecycle"], cleanup=True),
            "attr.set": self.meta(True, "applied_to_host_runtime", ["runtime.write"], side_effects=["runtime_properties", "network"], supports_rollback=True),
            "attr.checkpoint": self.meta(checkpoint=True),
            "attr.rollback": self.meta(True, "rolled_back", ["runtime.write"], side_effects=["runtime_properties"], supports_rollback=True),
        }

    @staticmethod
    def meta(mutating=False, tier="read_only", capabilities=(), **extra):
        return {"mutating": mutating, "effect_tier": tier, "required_capabilities": list(capabilities), **extra}

    def plan(self, spec, **kwargs):
        return flow.plan_flow_spec(spec, parser=self.parser, operations=self.operations, **kwargs)

    def invalid(self, spec):
        with self.assertRaises(ValidationError):
            self.plan(spec)

    def test_variables_input_types_and_no_execution(self) -> None:
        spec = {"vars": {"project": "demo", "values": [3, 4]}, "steps": [{"id": "read", "args": ["project", "info", "${vars.project}"], "stdin_json": {"value": "${vars.values[1]}"}}]}
        original = copy.deepcopy(spec)
        plan = self.plan(spec, vars_list=["project=override"])
        self.assertEqual(plan["steps"][0]["input"], {"args": ["project", "info", "override"], "stdin_json": {"value": 4}})
        self.assertEqual(spec, original)
        self.assertEqual(plan["effect_tier"], "previewed")
        self.assertFalse(plan["applied"])
        self.handler.assert_not_called()
        json.dumps(plan)

    def test_known_and_deferred_conditions(self) -> None:
        spec = {"vars": {"count": 4}, "steps": [
            {"id": "read", "args": ["project", "info", "demo"], "when": "${vars.count} >= 2", "assert": "${steps.read.ok} == true"},
            {"id": "write", "args": ["project", "set", "demo", "--value", "${steps.read.data.value}", "--mode", "${steps.read.data.mode}"], "when": "not ${steps.read.ok}", "stdin_json": "${steps.read.data}"},
        ]}
        result = self.plan(spec)
        self.assertTrue(result["steps"][0]["when"]["result"])
        row = result["steps"][1]
        self.assertIsNone(row["when"]["result"])
        self.assertEqual(row["dependencies"], ["read"])
        self.assertEqual(row["input"]["args"][-1], "${steps.read.data.mode}")
        # Planning must not modify the live parser's type/choice validation.
        with patch("sys.stderr", new_callable=lambda: __import__("io").StringIO()):
            with self.assertRaises(SystemExit):
                self.parser.parse_args(row["input"]["args"])
        self.handler.assert_not_called()

    def test_invalid_shapes_parameters_operations_and_ids(self) -> None:
        cases = [None, [], {}, {"steps": []}, {"steps": [1]},
                 {"steps": [{"args": ["missing"]}]},
                 {"steps": [{"args": ["project", "info"]}]},
                 {"steps": [{"args": ["project", "set", "demo", "--value", "bad"]}]},
                 {"steps": [{"args": ["project", "set", "demo", "--value", 2, "--mode", "bad"]}]},
                 {"steps": [{"args": ["project", "--help"]}]},
                 {"steps": [{"args": ["flow", "run"]}]},
                 {"steps": [{"args": ["daemon", "start"]}]},
                 {"steps": [{"id": "step_2", "sleep_ms": 0}, {"sleep_ms": 0}]},
                 {"steps": [{"id": "x", "sleep_ms": 0}, {"id": "x", "repeat": 2, "steps": [{"sleep_ms": 0}]}]},
                 {"steps": [{"repeat": 2, "foreach": [1], "sleep_ms": 0}]},
                 {"steps": [{"sleep_ms": 0, "steps": [{"sleep_ms": 0}]}]},
                 {"steps": [{"repeat": True, "sleep_ms": 0}]},
                 {"steps": [{"args": ["project", "info", "demo"], "stdin": "a", "stdin_json": {}}]}]
        for spec in cases:
            with self.subTest(spec=spec):
                self.invalid(spec)

    def test_reference_validation(self) -> None:
        for expr in ("${vars.missing}", "${vars.list[9]}", "${steps.later.data}", "${steps.self.data}", "${env.secret}", "${loop.item}", "${vars..name}", "${vars.name", "${}"):
            with self.subTest(expr=expr):
                self.invalid({"vars": {"list": [1], "name": "demo"}, "steps": [{"id": "self", "args": ["project", "info", expr]}, {"id": "later", "sleep_ms": 0}]})
        self.invalid({"steps": [{"id": "read", "sleep_ms": 0}, {"assert": "${steps.read.duration_ms} > 0"}]})

    def test_quoted_path_and_post_command_assertion(self) -> None:
        result = self.plan({"vars": {"a.b": {"中文": ["demo"]}}, "steps": [
            {"id": "read", "args": ["project", "info", "${vars['a.b'].中文[0]}"], "assert": "${steps.read.data['a.b']} >= 0"},
        ]})
        self.assertEqual(result["steps"][0]["input"]["args"][-1], "demo")
        self.assertIn("steps.read.data['a.b']", result["steps"][0]["deferred_references"])

    def test_conditions_must_be_parseable(self) -> None:
        for condition in ("${vars.n} >", "${vars.n} === 1", "${vars.n} > 1 && true", "${vars.n} < 2 < 3", "not ", {"bad": True}, "a > b"):
            with self.subTest(condition=condition):
                self.invalid({"vars": {"n": 2}, "steps": [{"when": condition, "sleep_ms": 0}]})
        for key in ("when", "assert", "while", "break_when", "until"):
            step = {"sleep_ms": 0, key: "${vars.missing}"}
            if key in ("while", "break_when", "until"):
                step["repeat"] = 1
            with self.subTest(field=key):
                self.invalid({"steps": [step]})

    def test_repeat_foreach_expansion_and_scope(self) -> None:
        spec = {"vars": {"item": "outer"}, "steps": [
            {"id": "batch", "foreach": ["one", "two"], "steps": [{"id": "read", "args": ["project", "info", "${vars.item}-${loop.index}"]}]},
            {"id": "after", "args": ["project", "info", "${vars.item}"]},
            {"id": "repeat", "repeat": 3, "max_iterations": 2, "args": ["project", "info", "${loop.iteration}"]},
        ]}
        result = self.plan(spec)
        reads = [r for r in result["steps"] if r["operation"] == "project.info"]
        self.assertEqual([r["input"]["args"][-1] for r in reads], ["one-0", "two-1", "outer", "1", "2"])
        self.assertEqual(len({r["plan_id"] for r in result["steps"]}), result["steps_total"])
        self.assertEqual(result["vars"]["item"], "outer")

    def test_dynamic_loops_remain_templates(self) -> None:
        result = self.plan({"steps": [
            {"id": "read", "args": ["project", "info", "demo"]},
            {"id": "dynamic", "foreach": "${steps.read.data.items}", "args": ["project", "info", "${loop.item}"]},
            {"id": "until", "while": "${steps.read.ok}", "max_iterations": 3, "steps": [{"id": "wait", "sleep_ms": 0}]},
        ]})
        loops = [r for r in result["steps"] if r["operation"] == "flow.loop"]
        self.assertTrue(all(r["loop"]["dynamic"] for r in loops))
        self.assertTrue(result["steps"][2]["template"])
        self.assertEqual(result["steps"][2]["input"]["args"][-1], "${loop.item}")
        self.handler.assert_not_called()

    def test_plan_expansion_is_bounded(self) -> None:
        with self.assertRaises(ValidationError):
            self.plan({"steps": [{"repeat": 100000000, "sleep_ms": 0}]}, max_expanded_steps=4)
        with self.assertRaises(UsageError):
            self.plan({"steps": [{"sleep_ms": 0}]}, max_expanded_steps=0)

    def test_effects_capabilities_transport_and_rollback(self) -> None:
        result = self.plan({"steps": [
            {"id": "checkpoint", "args": ["attr", "checkpoint"]},
            {"id": "preview", "args": ["project", "set", "demo", "--value", 2]},
            {"id": "disk", "args": ["project", "set", "demo", "--value", 2, "--apply"]},
            {"id": "runtime", "args": ["attr", "set"]},
            {"id": "start", "args": ["host", "start"]},
        ]})
        summary = result["side_effect_summary"]
        self.assertTrue(result["mutating"])
        self.assertEqual(result["required_capabilities"], ["host.control", "project.write", "runtime.write"])
        self.assertEqual(result["steps"][1]["effect_tier"], "previewed")
        self.assertEqual(result["steps"][2]["effect_tier"], "applied_to_disk")
        self.assertEqual(summary["side_effects"], ["host_lifecycle", "network", "project_files", "runtime_properties"])
        self.assertEqual(summary["checkpoints"], ["steps/1:checkpoint"])
        self.assertNotIn("steps/4:runtime", summary["non_rollbackable_steps"])
        self.assertTrue(all(r["transport"]["actual"] is None for r in result["steps"]))
        self.handler.assert_not_called()

    def test_finally_defaults_read_only_or_cleanup(self) -> None:
        base = {"steps": [{"sleep_ms": 0}], "finally": [{"args": ["attr", "set"]}]}
        self.invalid(base)
        base["finally"][0]["allow_mutating"] = True
        self.assertTrue(self.plan(base)["mutating"])
        base["finally"] = [{"args": ["host", "stop"]}]
        self.assertTrue(self.plan(base)["mutating"])
        base["finally"] = [{"repeat": 2, "steps": [{"args": ["attr", "set"]}]}]
        self.invalid(base)

    def test_on_error_cannot_supply_unconditional_finally_result(self) -> None:
        self.invalid({"steps": [{"sleep_ms": 0}], "on_error": [{"id": "repair", "sleep_ms": 0}], "finally": [{"assert": "${steps.repair.ok}"}]})

    def test_missing_effect_capability_metadata_is_rejected(self) -> None:
        for meta in ({}, {"mutating": False}, self.meta(required_capabilities=None), self.meta(side_effects="network")):
            self.operations["project.info"] = meta
            with self.subTest(meta=meta):
                self.invalid({"steps": [{"args": ["project", "info", "demo"]}]})
        self.operations.pop("project.info")
        self.invalid({"steps": [{"args": ["project", "info", "demo"]}]})

    def test_sources_and_wrappers_do_not_create_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RuntimeConfig.load(bin_dir=root / "bin", project_dir=root / "projects", state_dir=root / "state")
            spec = {"steps": [{"args": ["host", "start"]}]}
            common = {"parser": self.parser, "operations": self.operations}
            result = flow.flow_plan(cfg, spec_json=json.dumps(spec), **common)
            self.assertEqual(result.data["source"], "<inline>")
            self.assertFalse(cfg.state_dir.exists())
            spec_path = root / "input.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8-sig")
            validation = flow.flow_validate(cfg, spec_file=str(spec_path), **common)
            self.assertTrue(validation.data["valid"])
            cfg.state_dir.mkdir()
            (cfg.state_dir / "flows").mkdir()
            (cfg.state_dir / "flows" / "example.json").write_text(json.dumps(spec), encoding="utf-8")
            before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            saved = flow.flow_plan(cfg, name="example", **common)
            self.assertEqual(saved.data["source"], "macro:example")
            self.assertEqual(before, {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()})
            with self.assertRaises(UsageError):
                flow.flow_plan(cfg, spec_json="[]", **common)
            with self.assertRaises(UsageError):
                flow.flow_plan(cfg, spec_json="{", **common)
            with self.assertRaises(UsageError):
                flow.flow_plan(cfg, spec_json="{}", name="example", **common)
        self.handler.assert_not_called()

    def test_global_path_inheritance_and_validation_receipt(self) -> None:
        spec = {"steps": [{"args": ["project", "info", "demo", "--json", "--state-dir", "elsewhere", "--project-dir=elsewhere", "--local"]}]}
        result = flow.validate_flow_spec(spec, parser=self.parser, operations=self.operations)
        self.assertTrue(result["valid"])
        self.assertNotIn("steps", result)
        self.assertEqual(self.plan(spec)["steps"][0]["input"]["args"], ["project", "info", "demo"])

    def test_condition_reference_values_keep_runner_semantics(self) -> None:
        # A string obtained from a full reference is a truthy value, not a
        # second expression to parse (e.g. a component name containing '>').
        spec = {"vars": {"text": "a > b", "items": [1]}, "steps": [
            {"when": "${vars.text}", "sleep_ms": 0},
            {"when": "${vars.items}", "sleep_ms": 0},
        ]}
        result = self.plan(spec)
        self.assertTrue(all(r["when"]["result"] for r in result["steps"]))

    def test_dynamic_loop_item_paths_and_empty_foreach(self) -> None:
        spec = {"steps": [
            {"id": "read", "args": ["project", "info", "demo"]},
            {"id": "loop", "foreach": "${steps.read.data.items}", "args": ["project", "info", "${vars.item.name}-${loop.item.name}"]},
        ]}
        result = self.plan(spec)
        self.assertIn("vars.item.name", result["steps"][2]["deferred_references"])
        self.assertIn("loop.item.name", result["steps"][2]["deferred_references"])
        self.invalid({"steps": [
            {"foreach": [], "steps": [{"id": "never", "sleep_ms": 0}]},
            {"assert": "${steps.never.ok}"},
        ]})

    def test_nonfinite_durations_are_rejected(self) -> None:
        for value in (float("inf"), float("nan"), True):
            with self.subTest(value=value):
                self.invalid({"steps": [{"sleep_ms": value}]})

    def test_unknown_effects_are_not_claimed_safe(self) -> None:
        self.operations["attr.set"].pop("side_effects")
        result = self.plan({"steps": [{"args": ["attr", "set"]}]})
        self.assertEqual(result["side_effect_summary"]["unknown_effect_steps"], ["steps/1:step_1"])
        self.assertEqual(result["side_effect_summary"]["non_rollbackable_steps"], [])

    def test_existing_run_keeps_failure_and_finally_behavior(self) -> None:
        # The isolated checkout predates history_store; use only an audit stub,
        # never a real host. The execution implementation itself is unchanged.
        history = types.ModuleType("vision_cli.history_store")
        history.new_trace_id = lambda: "trace-test"
        history.record_event = lambda *a, **k: None
        history.estimate_json_bytes = lambda *a, **k: 0
        spec = {"steps": [
            {"id": "first", "args": ["project", "info", "demo"]},
            {"id": "fail", "assert": "false"},
            {"id": "not_run", "args": ["project", "info", "demo"]},
        ], "finally": [{"id": "cleanup", "sleep_ms": 0}]}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"vision_cli.history_store": history}), patch("vision_cli.cli.build_parser", return_value=self.parser):
            cfg = RuntimeConfig.load(bin_dir=tmp, project_dir=tmp, state_dir=tmp)
            result = flow.flow_run(cfg, spec_json=json.dumps(spec))
        self.assertEqual(result.returncode, 4)
        self.assertEqual([r["id"] for r in result.data["results"]], ["first", "fail"])
        self.assertEqual(result.data["finally_results"][0]["id"], "cleanup")
        self.assertEqual(result.data["steps_total"], 3)
        self.handler.assert_called_once()

    def _run_flow(self, spec, **kwargs):
        history = types.ModuleType("vision_cli.history_store")
        history.new_trace_id = lambda: "trace-test"
        history.record_event = lambda *a, **k: None
        history.estimate_json_bytes = lambda *a, **k: 0
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            sys.modules, {"vision_cli.history_store": history}
        ), patch("vision_cli.cli.build_parser", return_value=self.parser):
            cfg = RuntimeConfig.load(bin_dir=tmp, project_dir=tmp, state_dir=tmp)
            return flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)

    def test_run_attaches_plan_summary_without_side_effect_probe(self) -> None:
        result = self._run_flow({"steps": [{"id": "read", "args": ["project", "info", "demo"]}]})
        self.assertEqual(result.returncode, 0)
        self.handler.assert_called_once()
        summary = result.data["plan_summary"]
        self.assertEqual(summary["steps_total"], 1)
        self.assertFalse(summary["mutating"])
        self.assertEqual(summary["required_capabilities"], [])
        self.assertIn("side_effect_summary", summary)
        self.assertIsInstance(summary["warnings"], list)
        self.assertTrue(result.data["run_id"])
        self.assertNotIn("plan_error", result.data)
        # Reliably mapped effect metadata for the simple command step.
        row = result.data["results"][0]
        self.assertFalse(row["mutating"])
        self.assertEqual(row["effect_tier"], "none")

    def test_strict_plan_rejects_invalid_flow_before_handlers(self) -> None:
        spec = {"steps": [{"args": ["project", "set", "demo", "--value", "bad"]}]}
        with self.assertRaises(ValidationError):
            self._run_flow(spec, strict_plan=True)
        self.handler.assert_not_called()

    def test_plan_failure_is_non_blocking_by_default(self) -> None:
        spec = {"steps": [{"id": "read", "args": ["project", "info", "demo"]}]}
        with patch.object(flow, "plan_flow_spec", side_effect=ValidationError("plan boom")):
            result = self._run_flow(spec)
        self.assertEqual(result.returncode, 0)
        self.assertIn("plan_error", result.data)
        self.assertIsNone(result.data["plan_summary"])
        self.handler.assert_called_once()

    def test_stop_after_pauses_marks_skipped_and_runs_finally(self) -> None:
        spec = {
            "steps": [
                {"id": "first", "args": ["project", "info", "demo"]},
                {"id": "second", "args": ["project", "info", "demo"]},
                {"id": "third", "sleep_ms": 0},
            ],
            "finally": [{"id": "cleanup", "sleep_ms": 0}],
        }
        result = self._run_flow(spec, stop_after="first")
        self.assertEqual(result.returncode, 0)
        self.assertEqual([r["id"] for r in result.data["results"]], ["first", "second", "third"])
        self.assertFalse(result.data["results"][0].get("skipped", False))
        self.assertTrue(result.data["results"][1]["skipped"])
        self.assertEqual(result.data["results"][1]["reason"], "stop_after")
        self.assertEqual(result.data["results"][2]["reason"], "stop_after")
        self.assertTrue(result.data["paused"])
        self.assertEqual(result.data["pause_reason"], "stop_after")
        self.assertEqual(result.data["next_step"], "second")
        self.assertEqual(result.data["completed_steps"], ["first"])
        self.assertEqual(result.data["steps_executed"], 1)
        self.assertEqual(result.data["steps_skipped"], 2)
        self.assertEqual(result.data["finally_results"][0]["id"], "cleanup")
        self.handler.assert_called_once()

    def test_stop_after_does_not_trigger_on_error(self) -> None:
        spec = {
            "steps": [{"id": "first", "args": ["project", "info", "demo"]}, {"id": "second", "sleep_ms": 0}],
            "on_error": [{"id": "repair", "args": ["project", "info", "demo"]}],
        }
        result = self._run_flow(spec, stop_after="first")
        self.assertNotIn("on_error_results", result.data)
        self.handler.assert_called_once()

    def test_stop_after_unknown_step_is_rejected(self) -> None:
        spec = {"steps": [{"id": "first", "args": ["project", "info", "demo"]}]}
        with self.assertRaises(ValidationError):
            self._run_flow(spec, stop_after="missing")
        self.handler.assert_not_called()

    def test_max_steps_pauses_at_boundary(self) -> None:
        spec = {"steps": [{"id": "a", "sleep_ms": 0}, {"id": "b", "sleep_ms": 0}, {"id": "c", "sleep_ms": 0}]}
        result = self._run_flow(spec, max_steps=2)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.data["paused"])
        self.assertEqual(result.data["pause_reason"], "max_steps")
        self.assertEqual(result.data["next_step"], "c")
        self.assertEqual(result.data["completed_steps"], ["a", "b"])
        self.assertEqual(result.data["steps_executed"], 2)
        self.assertTrue(result.data["results"][2]["skipped"])
        self.assertEqual(result.data["results"][2]["reason"], "max_steps")

    def test_max_steps_must_be_positive_integer(self) -> None:
        spec = {"steps": [{"sleep_ms": 0}]}
        for bad in (0, -1, True, "2"):
            with self.subTest(bad=bad), self.assertRaises(UsageError):
                self._run_flow(spec, max_steps=bad)
        self.handler.assert_not_called()

    def test_finally_mutation_is_enforced_only_by_strict_plan(self) -> None:
        spec = {"steps": [{"sleep_ms": 0}], "finally": [{"args": ["attr", "set"]}]}
        legacy = self._run_flow(spec)
        self.assertEqual(legacy.returncode, 0)
        self.assertIn("plan_error", legacy.data)
        self.assertEqual(legacy.data["finally_results"][0]["ok"], True)
        self.handler.assert_called_once()

        self.handler.reset_mock()
        with self.assertRaises(ValidationError):
            self._run_flow(spec, strict_plan=True)
        self.handler.assert_not_called()

    def test_run_without_new_flags_keeps_legacy_shape(self) -> None:
        spec = {"steps": [{"id": "first", "args": ["project", "info", "demo"]}, {"id": "fail", "assert": "false"}]}
        result = self._run_flow(spec)
        self.assertEqual(result.returncode, 4)
        self.assertEqual([r["id"] for r in result.data["results"]], ["first", "fail"])
        self.assertNotIn("paused", result.data)
        self.assertIsNotNone(result.data["plan_summary"])

    # ---- Phase C: persisted run records, resume, cancel and listing ----

    @staticmethod
    def _history_stub():
        history = types.ModuleType("vision_cli.history_store")
        history.new_trace_id = lambda: "trace-test"
        history.record_event = lambda *a, **k: None
        history.estimate_json_bytes = lambda *a, **k: 0
        return history

    def _run_on_cfg(self, cfg, spec, **kwargs):
        with patch.dict(sys.modules, {"vision_cli.history_store": self._history_stub()}), patch(
            "vision_cli.cli.build_parser", return_value=self.parser
        ):
            return flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)

    def _resume_on_cfg(self, cfg, run_id, **kwargs):
        with patch.dict(sys.modules, {"vision_cli.history_store": self._history_stub()}), patch(
            "vision_cli.cli.build_parser", return_value=self.parser
        ):
            return flow.flow_resume(cfg, run_id, **kwargs)

    @staticmethod
    def _cfg(root: Path) -> RuntimeConfig:
        return RuntimeConfig.load(bin_dir=root / "bin", project_dir=root / "projects", state_dir=root / "state")

    def test_run_persists_record_and_inspect_reads_it(self) -> None:
        spec = {
            "vars": {"project": "demo"},
            "steps": [
                {"id": "first", "args": ["project", "info", "${vars.project}"]},
                {"id": "second", "sleep_ms": 0},
            ],
            "finally": [{"id": "cleanup", "sleep_ms": 0}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            result = self._run_on_cfg(cfg, spec)
            self.assertEqual(result.returncode, 0)
            run_id = result.data["run_id"]
            self.assertTrue((cfg.state_dir / "flow_runs" / f"{run_id}.json").is_file())

            inspected = flow.flow_inspect(cfg, run_id)
            record = inspected.data
            self.assertEqual(record["run_id"], run_id)
            self.assertEqual(record["status"], flow_run_store.STATUS_COMPLETED)
            self.assertEqual(record["source"], "<inline>")
            self.assertEqual(record["vars"], {"project": "demo"})
            self.assertEqual(record["completed_steps"], ["first", "second"])
            self.assertIsNone(record["next_step"])
            self.assertTrue(record["created_at"])
            self.assertTrue(record["updated_at"])
            self.assertTrue(record["finally_executed"])
            self.assertFalse(record["on_error_executed"])
            # The static plan also expands the finally block: 2 steps + 1 finally.
            self.assertEqual(record["plan_summary"]["steps_total"], 3)
            self.assertEqual(record["step_results"]["first"]["data"], {"value": 7})
            self.assertEqual(record["step_results"]["second"]["data"], {"slept_ms": 0.0})
            for sid in ("first", "second"):
                for field in ("id", "op", "ok", "returncode", "data"):
                    self.assertIn(field, record["step_results"][sid])

            listed = flow.flow_runs(cfg)
            self.assertEqual(listed.data["count"], 1)
            self.assertEqual(listed.data["runs"][0]["run_id"], run_id)
            self.assertEqual(listed.data["runs"][0]["status"], flow_run_store.STATUS_COMPLETED)

            with self.assertRaises(UsageError):
                flow.flow_inspect(cfg, "missing")

    def test_resume_only_runs_remaining_steps_and_never_repeats_finally(self) -> None:
        spec = {
            "steps": [
                {"id": "first", "args": ["project", "info", "demo"]},
                {"id": "second", "args": ["project", "info", "demo"]},
                {"id": "third", "sleep_ms": 0},
            ],
            "finally": [{"id": "cleanup", "args": ["project", "info", "demo"]}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            paused = self._run_on_cfg(cfg, spec, stop_after="first")
            self.assertEqual(paused.returncode, 0)
            self.assertTrue(paused.data["paused"])
            run_id = paused.data["run_id"]
            # first step + finally cleanup
            self.assertEqual(self.handler.call_count, 2)

            record = flow.flow_inspect(cfg, run_id).data
            self.assertEqual(record["status"], flow_run_store.STATUS_PAUSED)
            self.assertEqual(record["next_step"], "second")
            self.assertEqual(record["completed_steps"], ["first"])
            self.assertTrue(record["finally_executed"])
            self.assertEqual(set(record["step_results"]), {"first"})

            self.handler.reset_mock()
            resumed = self._resume_on_cfg(cfg, run_id)
            self.assertEqual(resumed.returncode, 0)
            self.assertTrue(resumed.data["resumed"])
            self.assertEqual(resumed.data["resumed_from"], "second")
            self.assertEqual([r["id"] for r in resumed.data["results"]], ["first", "second", "third"])
            # Only "second" ran; finally was already executed before the pause.
            self.assertEqual(self.handler.call_count, 1)

            final = flow.flow_inspect(cfg, run_id).data
            self.assertEqual(final["status"], flow_run_store.STATUS_COMPLETED)
            self.assertEqual(final["completed_steps"], ["first", "second", "third"])
            self.assertIsNone(final["next_step"])
            self.assertTrue(final["finally_executed"])
            self.assertEqual(set(final["step_results"]), {"first", "second", "third"})

            with self.assertRaises(UsageError):
                flow.flow_resume(cfg, run_id)

    def test_cancel_rules_and_idempotence(self) -> None:
        spec = {
            "steps": [{"id": "first", "args": ["project", "info", "demo"]}, {"id": "second", "sleep_ms": 0}],
            "finally": [{"id": "cleanup", "sleep_ms": 0}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            paused = self._run_on_cfg(cfg, spec, stop_after="first")
            run_id = paused.data["run_id"]

            cancelled = flow.flow_cancel(cfg, run_id)
            self.assertTrue(cancelled.data["cancelled"])
            self.assertFalse(cancelled.data["already_cancelled"])
            self.assertFalse(cancelled.data["process_stopped"])
            self.assertEqual(cancelled.data["previous_status"], flow_run_store.STATUS_PAUSED)
            self.assertEqual(flow.flow_inspect(cfg, run_id).data["status"], flow_run_store.STATUS_CANCELLED)

            again = flow.flow_cancel(cfg, run_id)
            self.assertFalse(again.data["cancelled"])
            self.assertTrue(again.data["already_cancelled"])
            self.assertEqual(again.data["status"], flow_run_store.STATUS_CANCELLED)

            with self.assertRaises(UsageError):
                flow.flow_resume(cfg, run_id)

            running_id = "running-run"
            flow_run_store.create_run(
                cfg,
                run_id=running_id,
                source="inline",
                vars_map={},
                spec={"steps": [{"id": "only", "sleep_ms": 0}]},
                step_ids=["only"],
                status=flow_run_store.STATUS_RUNNING,
            )
            running_cancel = flow.flow_cancel(cfg, running_id)
            self.assertTrue(running_cancel.data["cancelled"])
            self.assertEqual(running_cancel.data["previous_status"], flow_run_store.STATUS_RUNNING)
            self.assertEqual(flow.flow_inspect(cfg, running_id).data["status"], flow_run_store.STATUS_CANCELLED)

            done = self._run_on_cfg(cfg, {"steps": [{"id": "only", "sleep_ms": 0}]})
            with self.assertRaises(UsageError):
                flow.flow_cancel(cfg, done.data["run_id"])

    def test_resume_failure_runs_on_error_and_finally(self) -> None:
        spec = {
            "steps": [{"id": "first", "sleep_ms": 0}, {"id": "fail", "assert": "false"}],
            "on_error": [{"id": "repair", "sleep_ms": 0}],
            "finally": [{"id": "cleanup", "sleep_ms": 0}],
        }
        first_result = {
            "id": "first",
            "op": "flow.sleep",
            "ok": True,
            "returncode": 0,
            "phase": "ok",
            "data": {"slept_ms": 0.0},
            "error": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            flow_run_store.create_run(
                cfg,
                run_id="resume-fail",
                source="inline",
                vars_map={},
                spec=spec,
                step_ids=["first", "fail"],
                status=flow_run_store.STATUS_PAUSED,
                next_step="fail",
            )
            flow_run_store.update_run(
                cfg,
                "resume-fail",
                status=flow_run_store.STATUS_PAUSED,
                completed_steps=["first"],
                step_results={"first": first_result},
                result_rows={"first": {k: first_result[k] for k in ("id", "op", "ok", "returncode")}},
                finally_executed=False,
                on_error_executed=False,
            )

            result = self._resume_on_cfg(cfg, "resume-fail")
            self.assertEqual(result.returncode, 4)
            self.assertEqual([r["id"] for r in result.data["results"]], ["first", "fail"])
            self.assertEqual(result.data["on_error_results"][0]["id"], "repair")
            self.assertEqual(result.data["finally_results"][0]["id"], "cleanup")

            final = flow.flow_inspect(cfg, "resume-fail").data
            self.assertEqual(final["status"], flow_run_store.STATUS_FAILED)
            self.assertTrue(final["on_error_executed"])
            self.assertTrue(final["finally_executed"])
            # "completed" records attempted top-level steps (matching flow run's
            # existing paused output), including the step that failed.
            self.assertEqual(final["completed_steps"], ["first", "fail"])
            self.assertIsNone(final["next_step"])
            with self.assertRaises(UsageError):
                flow.flow_resume(cfg, "resume-fail")

    def test_inspect_reports_corrupt_record_without_deleting_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(Path(tmp))
            path = flow_run_store.run_path(cfg, "broken")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValidationError):
                flow.flow_inspect(cfg, "broken")
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class FlowStepRouteTests(unittest.TestCase):
    def test_plan_records_runtime_target_and_step_route(self) -> None:
        from vision_cli import cli

        spec = {
            "steps": [{
                "id": "read",
                "args": [
                    "skill", "list", "--compact", "--json",
                    "--transport", "native", "--execution", "direct",
                    "--runtime-target", "sandbox",
                ],
            }]
        }
        plan = flow.plan_flow_spec(
            spec, parser=cli.build_parser(), operations=cli._flow_operation_metadata()
        )
        self.assertEqual(plan["steps"][0]["transport"]["requested"], {
            "transport": "native", "execution": "direct", "target": "sandbox",
        })

    def test_step_route_overrides_parent_context_and_inherits_when_absent(self) -> None:
        from vision_cli.runtime_route import RuntimeRoute, current_route, use_route

        seen: dict[str, dict[str, str]] = {}
        handler = Mock(return_value=CommandResult(data={}))
        handler.side_effect = lambda _args: (
            seen.__setitem__("route", current_route().to_dict()) or CommandResult(data={})
        )
        parser = argparse.ArgumentParser()
        domains = parser.add_subparsers(dest="domain", required=True)
        probe = domains.add_parser("probe")
        probe.add_argument("--transport", choices=["auto", "native", "http"], default=argparse.SUPPRESS)
        probe.add_argument("--execution", choices=["auto", "direct", "daemon"], default=argparse.SUPPRESS)
        probe.add_argument("--runtime-target", dest="runtime_target",
                           choices=["auto", "host", "sandbox"], default=argparse.SUPPRESS)
        probe.set_defaults(op="probe.op", handler=handler)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(
                bin_dir=Path(tmp) / "bin",
                project_dir=Path(tmp) / "project",
                state_dir=Path(tmp) / "state",
            )
            ctx = {"vars": {}, "steps": {}}
            parent = RuntimeRoute("http", "direct", "host")
            with use_route(parent):
                inherited = flow._execute_step(
                    cfg, parser, {"id": "inherit", "args": ["probe"]}, "inherit", ctx, verbose=False
                )
            self.assertTrue(inherited["ok"])
            self.assertEqual(seen["route"], parent.to_dict())

            override = flow._execute_step(
                cfg, parser,
                {"id": "override", "args": ["probe", "--transport", "native", "--runtime-target", "sandbox"]},
                "override", ctx, verbose=False,
            )
            self.assertTrue(override["ok"])
            self.assertEqual(seen["route"], {
                "transport": "native", "execution": "auto", "target": "sandbox",
            })


if __name__ == "__main__":
    unittest.main()
