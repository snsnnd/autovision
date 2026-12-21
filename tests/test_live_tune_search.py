"""Live-tune search foundation integration (all host/attr calls are mocked).

Covers typed/conditional schemas, adaptive strategies (TPE / evolution),
early stopping and legacy candidate-ordering parity.  The host primitives are
replaced with the same fake pattern used by ``test_live_tune``.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import tuning_live
from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import CliError, UsageError
from vision_cli.search_space import space_fingerprint

COMPONENT = "斑点分析工具-1"
PROJECT = "demo"
METRIC = "当前斑点个数"

OBJECTIVE = {"metric": METRIC, "goal": "target", "target": 0, "tolerance": 0}


class LiveTuneSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "bin",
            project_dir=root / "projects",
            state_dir=root / "state",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _context(baseline_params: dict[str, str]) -> dict[str, object]:
        return {
            "project": PROJECT,
            "component": COMPONENT,
            "algo": "斑点分析工具",
            "links": {},
            "roi": None,
            "baseline_params": dict(baseline_params),
        }

    def _runtime_mocks(self, score_fn):
        """Patch attr primitives; ``score_fn`` maps applied params -> metric."""

        state: dict[str, object] = {
            "applied": {},
            "set_calls": [],
            "sample_calls": [],
            "rollback_calls": [],
        }

        def fake_attr_get(cfg, keys, **kwargs):
            return CommandResult(
                data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\Demo.xml"}}
            )

        def fake_attr_info(cfg, comp, **kwargs):
            return CommandResult(data={
                "attributes": [
                    {"name": METRIC, "value": "0", "output": True},
                    {"name": "x", "value": "0"},
                    {"name": "y", "value": "0"},
                    {"name": "二值化下限值", "value": "80"},
                ]
            })

        def fake_attr_checkpoint(cfg, targets, **kwargs):
            return CommandResult(
                data={"checkpoint_id": "cp1", "attrs": dict.fromkeys(targets, "80")}
            )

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
            metric_value = score_fn(dict(applied))
            frames = [
                {
                    "index": index,
                    "values": {key: str(metric_value) for key in keys},
                }
                for index in (1, 2)
            ]
            return CommandResult(data={
                "frames_collected": len(frames),
                "summary": {"numeric": {}, "categorical": {}},
                "frames": frames,
            })

        def fake_attr_rollback(cfg, checkpoint_id, **kwargs):
            state["rollback_calls"].append(checkpoint_id)
            return CommandResult(
                data={"restored_count": 3, "checkpoint_id": checkpoint_id}
            )

        return [
            mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=fake_attr_get),
            mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=fake_attr_info),
            mock.patch.object(
                tuning_live.rt_dom, "attr_checkpoint", side_effect=fake_attr_checkpoint
            ),
            mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=fake_attr_set),
            mock.patch.object(
                tuning_live.rt_dom, "attr_sample", side_effect=fake_attr_sample
            ),
            mock.patch.object(
                tuning_live.rt_dom, "attr_rollback", side_effect=fake_attr_rollback
            ),
        ], state

    def _call(self, context, **overrides):
        kwargs = {
            "project": PROJECT,
            "component": COMPONENT,
            "space": {"二值化下限值": ["80", "100"]},
            "objective": OBJECTIVE,
            "max_evals": 8,
            "confirm_live": True,
            "no_run_record": True,
            "cli_argv": ["vcli", "algo", "live-tune"],
        }
        kwargs.update(overrides)
        with mock.patch.object(
            tuning_live.algo_dom,
            "_resolve_component_tune_context",
            return_value=context,
        ):
            return tuning_live.algo_live_tune(self.cfg, **kwargs)

    def _run_live(self, context, score_fn, **overrides):
        patchers, state = self._runtime_mocks(score_fn)
        for patcher in patchers:
            patcher.start()
        try:
            result = self._call(context, settle_ms=0, **overrides)
        finally:
            for patcher in reversed(patchers):
                patcher.stop()
        return result, state

    # ---- schemas ---------------------------------------------------------
    def test_conditional_schema_is_accepted_and_expanded(self) -> None:
        space_schema = {
            "params": {
                "mode": {"type": "categorical", "values": ["basic", "advanced"]},
                "threshold": {
                    "type": "int",
                    "min": 0,
                    "max": 10,
                    "step": 5,
                    "when": {"param": "mode", "op": "==", "value": "advanced"},
                },
                "enabled": {"type": "bool", "default": True},
            }
        }
        context = self._context({"mode": "basic", "enabled": "true"})
        result = self._call(
            context,
            space=None,
            space_schema=space_schema,
            strategy="grid",
            max_evals=20,
            confirm_live=False,
        )

        data = result.data
        self.assertEqual(data["space_source"], "schema")
        self.assertFalse(data["adaptive"])
        self.assertEqual(data["space_fingerprint"], space_fingerprint(space_schema))
        self.assertEqual(set(data["space_schema"]["params"]), {"mode", "threshold", "enabled"})
        self.assertEqual(len(data["candidates"]), 8)
        for candidate in data["candidates"]:
            if candidate["mode"] == "basic":
                self.assertNotIn("threshold", candidate)
            else:
                self.assertIn("threshold", candidate)

    def test_schema_wins_when_both_space_inputs_are_supplied(self) -> None:
        context = self._context({"x": "0"})
        schema = {"params": {"x": {"type": "int", "min": 0, "max": 1, "step": 1}}}
        result = self._call(
            context,
            space={"ignored": ["a"]},
            space_schema=schema,
            strategy="grid",
            max_evals=4,
            confirm_live=False,
        )
        self.assertEqual(result.data["space_source"], "schema")
        self.assertIn("x", result.data["space_schema"]["params"])
        self.assertNotIn("ignored", result.data["space_schema"]["params"])
        self.assertTrue(all("ignored" not in c for c in result.data["candidates"]))

    def test_invalid_schema_is_rejected(self) -> None:
        context = self._context({"x": "0"})
        with self.assertRaises(CliError):
            self._call(
                context,
                space=None,
                space_schema={"params": {"x": {"type": "bogus"}}},
                confirm_live=False,
            )
        with self.assertRaises(UsageError):
            self._call(context, space=None, confirm_live=False)

    # ---- adaptive strategies --------------------------------------------
    def _adaptive_schema(self):
        return {
            "params": {
                "x": {"type": "int", "min": 0, "max": 3, "step": 1},
                "y": {"type": "int", "min": 0, "max": 3, "step": 1},
            }
        }

    @staticmethod
    def _distance(params: dict[str, str]) -> float:
        try:
            x = int(params.get("x", "0"))
            y = int(params.get("y", "0"))
        except (TypeError, ValueError):
            return 999.0
        return float(abs(x - 1) + abs(y - 2))

    def _run_adaptive(self, strategy: str):
        context = self._context({"x": "0", "y": "0"})
        result, state = self._run_live(
            context,
            self._distance,
            space=None,
            space_schema=self._adaptive_schema(),
            objective={"metric": METRIC, "goal": "target", "target": 0, "tolerance": 0},
            strategy=strategy,
            max_evals=12,
            seed=7,
            apply_best=False,
        )
        return result, state

    def test_tpe_is_deterministic_and_never_duplicates(self) -> None:
        first, _state = self._run_adaptive("tpe")
        second, _state = self._run_adaptive("tpe")

        first_params = [row["params"] for row in first.data["results"]]
        second_params = [row["params"] for row in second.data["results"]]
        self.assertEqual(first_params, second_params)
        self.assertEqual(len(first_params), 12)
        keys = {tuple(sorted(item.items())) for item in first_params}
        self.assertEqual(len(keys), len(first_params))
        for params in first_params:
            self.assertIn(params["x"], {"0", "1", "2", "3"})
            self.assertIn(params["y"], {"0", "1", "2", "3"})

    def test_evolution_is_deterministic_and_never_duplicates(self) -> None:
        first, _state = self._run_adaptive("evolution")
        second, _state = self._run_adaptive("evolution")

        first_params = [row["params"] for row in first.data["results"]]
        second_params = [row["params"] for row in second.data["results"]]
        self.assertEqual(first_params, second_params)
        self.assertEqual(len(first_params), 12)
        keys = {tuple(sorted(item.items())) for item in first_params}
        self.assertEqual(len(keys), len(first_params))

    def test_gp_is_deterministic_and_never_duplicates(self) -> None:
        first, _state = self._run_adaptive("gp")
        second, _state = self._run_adaptive("gp")

        first_params = [row["params"] for row in first.data["results"]]
        second_params = [row["params"] for row in second.data["results"]]
        self.assertEqual(first.data["strategy"], "gp")
        self.assertTrue(first.data["adaptive"])
        self.assertEqual(first_params, second_params)
        self.assertEqual(len(first_params), 12)
        keys = {tuple(sorted(item.items())) for item in first_params}
        self.assertEqual(len(keys), len(first_params))

    def test_bayesian_alias_maps_to_tpe(self) -> None:
        result, _state = self._run_adaptive("bayesian")
        self.assertEqual(result.data["strategy"], "tpe")
        self.assertTrue(result.data["adaptive"])

    # ---- early stopping --------------------------------------------------
    def test_early_stopping_patience_records_skipped_and_gate_still_runs(self) -> None:
        context = self._context({"二值化下限值": "80"})
        # Constant score: nothing ever improves, so patience is exhausted.
        result, state = self._run_live(
            context,
            lambda _applied: 0.0,
            space={"二值化下限值": ["80", "100", "120", "140", "160"]},
            objective={"metric": METRIC, "goal": "target", "target": 0, "tolerance": 0},
            max_evals=5,
            early_stop_patience=2,
            apply_best=True,
        )

        data = result.data
        self.assertTrue(data["early_stopped"])
        self.assertEqual(data["early_stop_reason"], "patience_exhausted")
        self.assertEqual(data["evaluated_count"], 3)
        self.assertEqual(data["not_run_count"], 2)
        statuses = [row["status"] for row in data["results"]]
        self.assertEqual(statuses, ["ok", "ok", "ok", "skipped", "skipped"])
        # Early stop is not cancellation: the significance gate still blocks
        # apply and the checkpoint is restored.
        self.assertFalse(data["applied_best"])
        self.assertTrue(data["apply_blocked"])
        self.assertTrue(data["restored"]["ok"])
        self.assertEqual(state["rollback_calls"], ["cp1"])

    def test_early_stopping_disabled_keeps_all_candidates(self) -> None:
        context = self._context({"二值化下限值": "80"})
        result, _state = self._run_live(
            context,
            lambda _applied: 0.0,
            space={"二值化下限值": ["80", "100", "120"]},
            objective={"metric": METRIC, "goal": "target", "target": 0, "tolerance": 0},
            max_evals=3,
            early_stop_patience=0,
        )
        self.assertFalse(result.data["early_stopped"])
        self.assertEqual(result.data["evaluated_count"], 3)
        self.assertEqual(result.data["not_run_count"], 0)
        self.assertTrue(all(row["status"] == "ok" for row in result.data["results"]))

    # ---- legacy parity and plan mode ------------------------------------
    def test_legacy_grid_order_is_unchanged(self) -> None:
        space = {"alpha": ["a", "b"], "beta": ["x", "y", "z"]}
        context = self._context({"alpha": "a", "beta": "x"})
        result = self._call(
            context,
            space=space,
            strategy="grid",
            max_evals=4,
            confirm_live=False,
        )
        expected = algo_dom._generate_candidates(dict(space), "grid", 4, 0)
        self.assertEqual(result.data["space_source"], "legacy")
        self.assertEqual(result.data["candidates"], expected)
        self.assertEqual(result.data["strategy"], "grid")

    def test_plan_only_adaptive_reports_estimates_without_host(self) -> None:
        context = self._context({"x": "0", "y": "0"})

        def forbidden(*_args, **_kwargs):
            raise AssertionError("plan-only must not touch the host")

        with mock.patch.object(tuning_live.algo_dom, "_resolve_component_tune_context", return_value=context), \
             mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=forbidden), \
             mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=forbidden):
            result = tuning_live.algo_live_tune(
                self.cfg,
                project=PROJECT,
                component=COMPONENT,
                space=None,
                space_schema=self._adaptive_schema(),
                objective=OBJECTIVE,
                strategy="tpe",
                max_evals=6,
                seed=3,
                early_stop_patience=2,
                min_delta=0.5,
                confirm_live=False,
            )

        data = result.data
        self.assertEqual(data["execution_mode"], "plan_only")
        self.assertTrue(data["adaptive"])
        self.assertEqual(data["candidates"], [])
        self.assertEqual(data["estimated_candidates"], 6)
        self.assertEqual(data["initial_candidates"], min(6, 10))
        self.assertEqual(data["early_stop_patience"], 2)
        self.assertEqual(data["min_delta"], 0.5)
        self.assertEqual(data["space_fingerprint"], space_fingerprint(self._adaptive_schema()))
        self.assertIsNone(data["checkpoint_id"])

    def test_invalid_early_stop_controls_are_rejected(self) -> None:
        context = self._context({"x": "0"})
        with self.assertRaises(UsageError):
            self._call(context, early_stop_patience=-1, confirm_live=False)
        with self.assertRaises(UsageError):
            self._call(context, early_stop_patience=1, min_delta=-0.1, confirm_live=False)


if __name__ == "__main__":
    unittest.main()
