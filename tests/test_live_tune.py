"""Live-host tuning backend contracts (all host/attr calls are mocked)."""

from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import command_registry as registry
from vision_cli import tune_run_store
from vision_cli import tuning_live
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult
from vision_cli.errors import UsageError, ValidationError

COMPONENT = "斑点分析工具-1"
PROJECT = "demo"


def _subparser(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> argparse.ArgumentParser:
    node = parser
    for name in path:
        action = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
        node = action.choices[name]
    return node


class LiveTuneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "bin",
            project_dir=root / "projects",
            state_dir=root / "state",
        )
        self.context = {
            "project": PROJECT,
            "component": COMPONENT,
            "algo": "斑点分析工具",
            "links": {},
            "roi": None,
            "baseline_params": {"二值化下限值": "80"},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- helpers ---------------------------------------------------------
    def _runtime_mocks(self, *, count_by_lower: dict[str, str] | None = None):
        """Patch attr primitives and return (patchers, captured state)."""
        state: dict[str, object] = {
            "applied": {},
            "set_calls": [],
            "sample_calls": [],
            "rollback_calls": [],
        }
        counts = dict(count_by_lower or {"80": "5", "100": "2"})

        def fake_attr_get(cfg, keys, **kwargs):
            return CommandResult(data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\Demo.xml"}})

        def fake_attr_info(cfg, comp, **kwargs):
            return CommandResult(data={
                "attributes": [
                    {"name": "当前斑点个数", "value": "0", "output": True},
                    {"name": "处理时间(us)", "value": "0", "output": True},
                    {"name": "二值化下限值", "value": "80"},
                ]
            })

        def fake_attr_checkpoint(cfg, targets, **kwargs):
            state["checkpoint_targets"] = list(targets)
            return CommandResult(data={"checkpoint_id": "cp1", "attrs": dict.fromkeys(targets, "80")})

        def fake_attr_set(cfg, pairs, **kwargs):
            state["set_calls"].append(list(pairs))
            applied = state["applied"]
            assert isinstance(applied, dict)
            for pair in pairs:
                key, value = pair.split("=", 1)
                applied[key.split(".", 1)[1]] = value
            return CommandResult(data={"writes": []})

        def fake_attr_sample(cfg, keys, **kwargs):
            state["sample_calls"].append({"keys": list(keys), "kwargs": dict(kwargs)})
            applied = state["applied"]
            assert isinstance(applied, dict)
            lower = str(applied.get("二值化下限值", "80"))
            count = counts.get(lower, "0")
            frames = []
            for index in (1, 2):
                values = {}
                for key in keys:
                    short = key.split(".", 1)[1]
                    values[key] = count if short == "当前斑点个数" else "1000"
                frames.append({"index": index, "values": values})
            return CommandResult(data={
                "frames_collected": len(frames),
                "summary": {"numeric": {}, "categorical": {}},
                "frames": frames,
            })

        def fake_attr_rollback(cfg, checkpoint_id, **kwargs):
            state["rollback_calls"].append(checkpoint_id)
            return CommandResult(data={"restored_count": 3, "checkpoint_id": checkpoint_id})

        patchers = [
            mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)),
            mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=fake_attr_get),
            mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=fake_attr_info),
            mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=fake_attr_checkpoint),
            mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=fake_attr_set),
            mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=fake_attr_sample),
            mock.patch.object(tuning_live.rt_dom, "attr_rollback", side_effect=fake_attr_rollback),
        ]
        return patchers, state

    def _call(self, **overrides):
        kwargs = {
            "project": PROJECT,
            "component": COMPONENT,
            "space": {"二值化下限值": ["80", "100"]},
            "objective": {"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            "max_evals": 8,
            "confirm_live": True,
            "no_run_record": True,
            "cli_argv": ["vcli", "algo", "live-tune"],
        }
        kwargs.update(overrides)
        return tuning_live.algo_live_tune(self.cfg, **kwargs)

    # ---- tests -----------------------------------------------------------
    def test_plan_only_without_confirm_live_writes_nothing(self) -> None:
        def forbidden(*_args, **_kwargs):
            raise AssertionError("plan-only must not touch the host or write a record")

        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)), \
             mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=forbidden), \
             mock.patch.object(tuning_live.tune_run_store, "write_run_record", side_effect=forbidden):
            result = self._call(confirm_live=False)

        self.assertEqual(result.returncode, 0)
        data = result.data
        self.assertTrue(data["requires_confirmation"])
        self.assertEqual(data["execution_mode"], "plan_only")
        self.assertIsNone(data["checkpoint_id"])
        self.assertIsNone(data["run_id"])
        self.assertEqual(len(data["candidates"]), 2)
        self.assertEqual(data["metrics"], ["当前斑点个数"])
        self.assertFalse((self.cfg.state_dir / "tune_runs").exists())
        self.assertFalse((self.cfg.state_dir / "checkpoints").exists())

    def test_project_mismatch_raises_before_checkpoint(self) -> None:
        def forbidden(*_args, **_kwargs):
            raise AssertionError("must not be called after project mismatch")

        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)), \
             mock.patch.object(
                 tuning_live.rt_dom, "attr_get",
                 return_value=CommandResult(data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\other.xml"}}),
             ), \
             mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=forbidden):
            with self.assertRaises(ValidationError) as caught:
                self._call()

        details = caught.exception.details
        self.assertEqual(details["actual_stem"], "other")
        self.assertEqual(details["expected_stem"], "demo")

    def test_missing_checkpoint_parameter_blocks_first_write(self) -> None:
        patchers, state = self._runtime_mocks()
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", return_value=CommandResult(
            data={"checkpoint_id": "partial", "attrs": {f"{COMPONENT}.二值化下限值": "80"}}
        )):
            with self.assertRaisesRegex(ValidationError, "未完整覆盖"):
                self._call(space={"二值化下限值": ["80"], "二值化上限值": ["200"]})
        self.assertEqual(state["set_calls"], [])

    def test_candidate_loop_sets_samples_scores_and_selects_best(self) -> None:
        patchers, _state = self._runtime_mocks(count_by_lower={"80": "5;", "100": "2;"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                result = self._call()
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        data = result.data
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(data["results"]), 2)
        self.assertTrue(all(row["status"] == "ok" for row in data["results"]))
        self.assertEqual(data["best"]["candidate_id"], "c002")
        self.assertEqual(data["best"]["score"], 0.0)
        self.assertEqual(data["recommendation"], {"二值化下限值": "100"})
        self.assertEqual(data["valid_count"], 2)
        self.assertEqual(data["execution_mode"], "live_host")
        self.assertFalse(data["applied_best"])
        self.assertTrue(data["restored"]["ok"])
        # Default restores the pre-candidate checkpoint.
        self.assertIn("cp1", _state["rollback_calls"])
        self.assertEqual(_state["checkpoint_targets"], [f"{COMPONENT}.二值化下限值"])

    def test_default_restores_checkpoint_and_apply_best_does_not(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                restored = self._call(apply_best=False)
                state["rollback_calls"].clear()
                kept = self._call(apply_best=True)
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        self.assertTrue(restored.data["restored"]["ok"])
        self.assertFalse(restored.data["applied_best"])
        self.assertEqual(len(state["rollback_calls"]), 0)
        self.assertTrue(kept.data["applied_best"])
        self.assertIsNone(kept.data["restored"])
        self.assertTrue(kept.data["apply"]["applied"])

    def test_apply_best_reapplies_winner_when_it_is_not_last(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                # Winner (100 -> score 0) is evaluated first, worse (80) last.
                result = self._call(
                    space={"二值化下限值": ["100", "80"]},
                    apply_best=True,
                )
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        self.assertTrue(result.data["applied_best"])
        self.assertTrue(result.data["apply"]["reapplied"])
        self.assertGreaterEqual(len(state["set_calls"]), 3)
        self.assertIn(f"{COMPONENT}.二值化下限值=100", state["set_calls"][-1])
        self.assertEqual(state["rollback_calls"], [])

    def test_one_candidate_failure_is_isolated(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        calls = {"count": 0}

        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                real_set = tuning_live.rt_dom.attr_set

                def flaky_set(cfg, pairs, **kwargs):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise ValidationError("严格属性预检失败: 二值化下限值 不存在")
                    return real_set(cfg, pairs, **kwargs)

                with mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=flaky_set):
                    result = self._call()
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        rows = result.data["results"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "runtime_failed")
        self.assertIn("ValidationError", rows[0]["failure_reason"])
        self.assertEqual(rows[1]["status"], "ok")
        self.assertEqual(result.data["best"]["candidate_id"], "c002")
        self.assertEqual(state["rollback_calls"], ["cp1"])

    def test_rollback_failure_is_not_reported_as_success(self) -> None:
        from vision_cli.errors import RuntimeFailure

        patchers, _state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                with mock.patch.object(
                    tuning_live.rt_dom,
                    "attr_rollback",
                    side_effect=RuntimeFailure("宿主已断开"),
                ):
                    result = self._call()
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        self.assertIsNotNone(result.data["best"])
        self.assertFalse(result.data["restored"]["ok"])
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.phase, "validation")
        self.assertTrue(result.partial)
        self.assertIn("回滚基线失败", result.error or "")
        self.assertEqual(result.data["write_state"], "mismatch")
        self.assertEqual(result.data["scope_states"], {"runtime": "mismatch"})

    def test_run_record_written_by_default_and_suppressed_by_flag(self) -> None:
        patchers, _state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                with mock.patch.object(
                    tuning_live.tune_run_store, "write_run_record",
                    return_value={"run_id": "run-1", "run_dir": "D:/state/tune_runs/run-1"},
                ) as writer:
                    recorded = self._call(no_run_record=False)
                with mock.patch.object(
                    tuning_live.tune_run_store, "write_run_record",
                    side_effect=AssertionError("must not write"),
                ) as suppressed:
                    unrecorded = self._call(no_run_record=True)
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        writer.assert_called_once()
        self.assertEqual(writer.call_args.kwargs["kind"], tune_run_store.KIND_LIVE_TUNE)
        self.assertEqual(writer.call_args.kwargs["dataset"], None)
        self.assertEqual(recorded.data["run_id"], "run-1")
        self.assertEqual(recorded.data["run_dir"], "D:/state/tune_runs/run-1")
        suppressed.assert_not_called()
        self.assertIsNone(unrecorded.data["run_id"])

    def test_expression_objective_requires_explicit_metrics(self) -> None:
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            with self.assertRaises(UsageError):
                self._call(
                    objective={"expression": "metric('当前斑点个数')"},
                    metrics=None,
                    confirm_live=False,
                )

    def test_apply_best_blocked_when_difference_not_significant(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "2", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                result = self._call(apply_best=True)
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        data = result.data
        self.assertFalse(data["applied_best"])
        self.assertTrue(data["apply_blocked"])
        self.assertTrue(data["apply_blocked_reason"])
        self.assertTrue(data["apply"]["blocked"])
        self.assertFalse(data["apply"]["applied"])
        self.assertTrue(data["restored"]["ok"])
        self.assertEqual(state["rollback_calls"], ["cp1"])
        self.assertIsNotNone(data["baseline"])
        self.assertEqual(data["baseline"]["status"], "ok")
        self.assertIsNotNone(data["decision"])
        self.assertFalse(data["decision"]["should_apply"])
        self.assertEqual(data["decision"]["verdict"], "equal")
        # Best candidate info is kept for inspection even when not applied.
        self.assertEqual(data["best"]["candidate_id"], "c001")

    def test_force_apply_keeps_blocked_candidate(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "2", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                result = self._call(apply_best=True, force_apply=True)
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        data = result.data
        self.assertTrue(data["applied_best"])
        self.assertFalse(data["apply_blocked"])
        self.assertEqual(data["decision"]["decision"], "apply_forced")
        self.assertTrue(data["decision"]["force_apply"])
        self.assertIsNone(data["restored"])
        self.assertEqual(state["rollback_calls"], [])

    def test_baseline_evaluation_failure_blocks_auto_apply(self) -> None:
        patchers, state = self._runtime_mocks(count_by_lower={"80": "5", "100": "2"})
        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=dict(self.context)):
            for patcher in patchers[1:]:
                patcher.start()
            try:
                real_sample = tuning_live.rt_dom.attr_sample
                calls = {"n": 0}

                def flaky_sample(*args, **kwargs):
                    calls["n"] += 1
                    # Two candidates are sampled first; the baseline is third.
                    if calls["n"] >= 3:
                        raise RuntimeError("baseline sampler unavailable")
                    return real_sample(*args, **kwargs)

                with mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=flaky_sample):
                    result = self._call(apply_best=True)
            finally:
                for patcher in reversed(patchers[1:]):
                    patcher.stop()

        data = result.data
        # The candidate is better, but without a real baseline it is not applied.
        self.assertEqual(data["best"]["candidate_id"], "c002")
        self.assertEqual(data["baseline"]["status"], "runtime_failed")
        self.assertFalse(data["applied_best"])
        self.assertTrue(data["apply_blocked"])
        self.assertEqual(data["decision"]["verdict"], "insufficient_data")
        self.assertTrue(data["restored"]["ok"])
        self.assertEqual(state["rollback_calls"], ["cp1"])

    def test_parser_and_registry_row_contract(self) -> None:
        from vision_cli.cli import build_parser

        parser = build_parser()
        registry.validate_parser_registry(parser)
        node = _subparser(parser, ("algo", "live-tune"))
        dests = {action.dest for action in node._actions}
        self.assertTrue({
            "project", "component", "space", "space_schema", "objective", "metrics",
            "constraints", "strategy", "max_evals", "seed", "frames", "warmup_frames",
            "interval", "settle_ms", "confirm_live", "apply_best", "no_run_record",
            "isolated", "discard_workspace", "link_mode", "early_stop_patience",
            "min_delta", "require_significance", "force_apply",
        } <= dests)
        self.assertEqual(node.get_default("link_mode"), "copy")
        self.assertTrue(node.get_default("require_significance"))
        self.assertFalse(node.get_default("force_apply"))
        self.assertEqual(node.get_default("early_stop_patience"), 0)
        strategy = next(a for a in node._actions if a.dest == "strategy")
        self.assertTrue({"tpe", "bayesian", "evolution", "gp"} <= set(strategy.choices))
        self.assertFalse(any("--apply" in action.option_strings for action in node._actions))

        spec = registry.get_command_spec("algo.live_tune")
        self.assertEqual(spec.command, ("algo", "live-tune"))
        self.assertEqual(spec.owner, "vision_cli/tuning_live.py:algo_live_tune")
        self.assertEqual(spec.effect_tier, "dynamic")
        self.assertFalse(spec.supports_apply)
        self.assertTrue(spec.capability.requires_host)
        json.dumps(spec.to_dict(), ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
