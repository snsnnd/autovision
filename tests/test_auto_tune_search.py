"""auto-tune search integration tests (no native kernel, no host)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.errors import UsageError
from vision_cli.search_space import space_fingerprint, validate_params


class DummySession:
    instances = 0

    def __init__(self, *_args, **_kwargs):
        type(self).instances += 1

    @classmethod
    def reset(cls):
        cls.instances = 0

    def open(self):
        return {"session": "dummy"}

    def prepare(self, *_args, **_kwargs):
        return {"prepared": True}

    def close_eval(self):
        return {"deleted": []}

    def close(self):
        return None


def _row(candidate_id: str, params: dict[str, str], images: list[str], score: float) -> dict:
    return {
        "candidate_id": candidate_id,
        "params": params,
        "status": "ok",
        "score": score,
        "outputs": {},
        "failure_reason": None,
        "images_evaluated": len(images),
        "failed_images": [],
        "per_image": [],
        "aggregate_stats": {},
        "duration_ms": 1.0,
        "term_scores": None,
        "script_terms": None,
    }


def _numeric(params: dict[str, str], key: str, default: float = 0.0) -> float:
    try:
        return float(params.get(key, default))
    except (TypeError, ValueError):
        return default


class AutoTuneSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        DummySession.reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b" / "Com_dll").mkdir(parents=True)
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b",
            project_dir=self.root / "p",
            state_dir=self.root / "s",
        )
        self.image = self.root / "sample.bmp"
        Image.new("L", (8, 6), color=128).save(self.image)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_image_dir(self, name: str, count: int) -> Path:
        directory = self.root / name
        directory.mkdir()
        for index in range(count):
            Image.new("L", (8, 6), color=40 + index).save(
                directory / f"img{index:02d}.bmp"
            )
        return directory

    def _run(self, evaluator, **kwargs):
        with mock.patch(
            "vision_cli.native_session.NativeSession", DummySession
        ), mock.patch.object(
            algo_dom, "_evaluate_candidate", side_effect=evaluator
        ):
            return algo_dom.algo_auto_tune(
                self.cfg,
                "斑点分析工具",
                wait_ms=10,
                no_run_record=True,
                **kwargs,
            )

    @staticmethod
    def _quadratic(*, candidate_id, params, images, **_kwargs):
        score = (
            (_numeric(params, "x") - 3.0) ** 2
            + (_numeric(params, "y") - 7.0) ** 2
        )
        return _row(candidate_id, dict(params), list(images), score), True

    @staticmethod
    def _constant(*, candidate_id, params, images, **_kwargs):
        return _row(candidate_id, dict(params), list(images), 1.0), True

    def test_schema_conditional_plan_normalizes_and_fingerprints(self) -> None:
        schema = {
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
        res = self._run(
            self._quadratic,
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="grid",
            max_evals=20,
            plan_only=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(DummySession.instances, 0)
        plan = res.data["plan"]
        self.assertEqual(plan["space_source"], "schema")
        self.assertEqual(plan["space_fingerprint"], space_fingerprint(schema))
        self.assertEqual(res.data["space_fingerprint"], space_fingerprint(schema))
        self.assertEqual(
            plan["space_schema"]["params"]["threshold"]["when"]["param"], "mode"
        )
        self.assertGreater(len(plan["candidates"]), 0)
        for candidate in plan["candidates"]:
            report = validate_params(schema, candidate)
            self.assertTrue(report["ok"])
            if candidate["mode"] == "basic":
                self.assertNotIn("threshold", candidate)
            else:
                self.assertIn("threshold", candidate)

    def test_tpe_is_deterministic_and_uses_evaluated_history(self) -> None:
        schema = {
            "params": {
                "x": {"type": "int", "min": 0, "max": 10, "step": 1},
                "y": {"type": "int", "min": 0, "max": 10, "step": 1},
            }
        }
        kwargs = dict(
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="tpe",
            max_evals=15,
            seed=3,
        )
        first = self._run(self._quadratic, **kwargs)
        second = self._run(self._quadratic, **kwargs)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(first.data["strategy_impl"], "tpe")
        self.assertEqual(first.data["candidates_evaluated"], 15)
        self.assertEqual(
            [row["params"] for row in first.data["results"]],
            [row["params"] for row in second.data["results"]],
        )
        scores = [row["score"] for row in first.data["results"]]
        self.assertEqual(first.data["best"]["score"], min(scores))

    def test_bayesian_alias_matches_tpe_stream(self) -> None:
        schema = {
            "params": {
                "x": {"type": "int", "min": 0, "max": 12, "step": 1},
                "y": {"type": "int", "min": 0, "max": 12, "step": 1},
            }
        }
        common = dict(
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            max_evals=12,
            seed=5,
        )
        tpe = self._run(self._quadratic, strategy="tpe", **common)
        bayes = self._run(self._quadratic, strategy="bayesian", **common)
        self.assertEqual(
            [row["params"] for row in tpe.data["results"]],
            [row["params"] for row in bayes.data["results"]],
        )
        self.assertEqual(bayes.data["strategy_impl"], "tpe")

    def test_gp_runs_in_sequential_adaptive_loop_when_exposed(self) -> None:
        from vision_cli.search_strategies import STRATEGIES

        if "gp" not in STRATEGIES:
            self.skipTest("search module does not expose gp")
        schema = {
            "params": {
                "x": {"type": "int", "min": 0, "max": 12, "step": 1},
                "y": {"type": "int", "min": 0, "max": 12, "step": 1},
            }
        }
        common = dict(
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="gp",
            max_evals=8,
            seed=4,
        )
        first = self._run(self._quadratic, **common)
        second = self._run(self._quadratic, **common)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(first.data["strategy_impl"], "gp")
        self.assertEqual(first.data["candidates_evaluated"], 8)
        self.assertEqual(
            [row["params"] for row in first.data["results"]],
            [row["params"] for row in second.data["results"]],
        )

    def test_evolution_is_deterministic(self) -> None:
        space = {"x": ["0", "1", "2", "3"], "y": ["a", "b", "c", "d"]}
        common = dict(
            image=str(self.image),
            space=space,
            objective={"metric": "x", "goal": "minimize"},
            strategy="evolution",
            max_evals=10,
            seed=9,
        )
        first = self._run(self._quadratic, **common)
        second = self._run(self._quadratic, **common)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(
            [row["params"] for row in first.data["results"]],
            [row["params"] for row in second.data["results"]],
        )
        self.assertEqual(len(first.data["results"]), 10)

    def test_early_stopping_reports_patience_and_disabled(self) -> None:
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 50, "step": 1}}
        }
        stopped = self._run(
            self._constant,
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="tpe",
            max_evals=10,
            seed=1,
            early_stop_patience=3,
            min_delta=0.0,
        )
        self.assertEqual(stopped.data["candidates_evaluated"], 4)
        self.assertTrue(stopped.data["early_stop"]["stop"])
        self.assertEqual(stopped.data["stop_reason"], "patience_exhausted")
        self.assertEqual(stopped.data["no_improvement"], 3)
        self.assertEqual(stopped.data["early_stop"]["patience"], 3)

        disabled = self._run(
            self._constant,
            image=str(self.image),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="tpe",
            max_evals=6,
            seed=1,
            early_stop_patience=0,
        )
        self.assertEqual(disabled.data["candidates_evaluated"], 6)
        self.assertFalse(disabled.data["early_stop"]["stop"])
        self.assertEqual(disabled.data["stop_reason"], "patience_disabled")

    def test_successive_halving_fidelity_and_promotions(self) -> None:
        images = self._make_image_dir("halving", 8)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 50, "step": 1}}
        }
        res = self._run(
            self._quadratic,
            image=str(images),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="successive_halving",
            max_evals=8,
            halving_rounds=3,
            reduction_factor=2.0,
            seed=1,
        )
        self.assertEqual(res.returncode, 0)
        rows = res.data["results"]
        # Largest initial count with round sum <= 8 is 4 (4 + 2 + 1 = 7).
        self.assertEqual(len(rows), 7)
        self.assertLessEqual(len(rows), 8)
        by_round: dict[int, list[dict]] = {}
        for row in rows:
            by_round.setdefault(row["round"], []).append(row)
        self.assertEqual({key: len(value) for key, value in by_round.items()}, {1: 4, 2: 2, 3: 1})
        self.assertEqual(
            {key: {row["images_evaluated"] for row in value} for key, value in by_round.items()},
            {1: {2}, 2: {4}, 3: {8}},
        )
        self.assertTrue(all(row["fidelity"] is not None for row in rows))
        plan = res.data["fidelity_plan"]
        self.assertEqual([item["candidates"] for item in plan], [4, 2, 1])
        self.assertEqual(sum(item["candidates"] for item in plan), len(rows))
        self.assertEqual(res.data["budget_mode"], "total")
        self.assertEqual(res.data["allocated_evaluations"], len(rows))
        self.assertEqual(res.data["evaluations_used"], len(rows))
        self.assertEqual(res.data["budget_remaining"], 8 - len(rows))
        best = res.data["best"]
        self.assertIsNotNone(best)
        self.assertEqual(best["round"], 3)
        self.assertEqual(best["images_evaluated"], 8)
        self.assertEqual(best["fidelity"], 1.0)
        self.assertEqual(res.data["best_fidelity"], 1.0)

    def test_hyperband_winner_is_full_fidelity(self) -> None:
        images = self._make_image_dir("hyperband", 6)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 50, "step": 1}}
        }
        res = self._run(
            self._quadratic,
            image=str(images),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="hyperband",
            max_evals=4,
            halving_rounds=3,
            reduction_factor=2.0,
            seed=1,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.data["fidelity_plan"]["kind"], "hyperband")
        self.assertTrue(any(row.get("bracket") is not None for row in res.data["results"]))
        rows = res.data["results"]
        self.assertLessEqual(len(rows), 4)
        self.assertEqual(res.data["budget_mode"], "total")
        self.assertEqual(res.data["evaluations_used"], len(rows))
        self.assertEqual(res.data["budget_remaining"], 4 - len(rows))
        self.assertEqual(
            res.data["allocated_evaluations"],
            sum(
                item["candidates"]
                for bracket in res.data["fidelity_plan"]["brackets"]
                for item in bracket["rounds"]
            ),
        )
        best = res.data["best"]
        self.assertIsNotNone(best)
        self.assertEqual(best["images_evaluated"], 6)
        self.assertEqual(best["fidelity"], 1.0)
        self.assertEqual(res.data["best_fidelity"], 1.0)

    def test_multi_fidelity_budget_is_a_hard_total_and_plan_matches_run(self) -> None:
        images = self._make_image_dir("budget", 8)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 100, "step": 1}}
        }
        for strategy in ("successive_halving", "hyperband"):
            for budget in (1, 3, 4, 7, 10):
                with self.subTest(strategy=strategy, budget=budget):
                    common = dict(
                        image=str(images),
                        space_schema=schema,
                        objective={"metric": "x", "goal": "minimize"},
                        strategy=strategy,
                        max_evals=budget,
                        halving_rounds=3,
                        reduction_factor=2.0,
                        seed=2,
                    )
                    planned = self._run(self._quadratic, plan_only=True, **common)
                    executed = self._run(self._quadratic, **common)
                    self.assertEqual(executed.returncode, 0)
                    rows = executed.data["results"]
                    # Hard total budget: promotions/re-evaluations included.
                    self.assertLessEqual(len(rows), budget)
                    self.assertEqual(executed.data["budget_mode"], "total")
                    self.assertEqual(executed.data["evaluations_used"], len(rows))
                    self.assertEqual(
                        executed.data["budget_remaining"], budget - len(rows)
                    )
                    # Plan-only and execution share the fitted schedule.
                    self.assertEqual(
                        planned.data["evaluation_estimate"],
                        executed.data["evaluation_estimate"],
                    )
                    self.assertEqual(
                        executed.data["evaluation_estimate"], len(rows)
                    )
                    self.assertEqual(
                        planned.data["plan"]["evaluation_estimate"],
                        executed.data["evaluation_estimate"],
                    )
                    plan = executed.data["fidelity_plan"]
                    if strategy == "successive_halving":
                        self.assertEqual(
                            sum(item["candidates"] for item in plan), len(rows)
                        )
                    else:
                        self.assertEqual(
                            sum(
                                item["candidates"]
                                for bracket in plan["brackets"]
                                for item in bracket["rounds"]
                            ),
                            len(rows),
                        )

    def test_multi_fidelity_budget_holds_for_fractional_reduction_factor(self) -> None:
        images = self._make_image_dir("budget_fractional", 9)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 100, "step": 1}}
        }
        for strategy in ("successive_halving", "hyperband"):
            for factor in (1.5, 1.7, 2.5):
                with self.subTest(strategy=strategy, factor=factor):
                    common = dict(
                        image=str(images),
                        space_schema=schema,
                        objective={"metric": "x", "goal": "minimize"},
                        strategy=strategy,
                        max_evals=20,
                        halving_rounds=3,
                        reduction_factor=factor,
                        seed=3,
                    )
                    planned = self._run(self._quadratic, plan_only=True, **common)
                    executed = self._run(self._quadratic, **common)
                    rows = executed.data["results"]
                    self.assertLessEqual(len(rows), 20)
                    self.assertEqual(
                        executed.data["evaluation_estimate"], len(rows)
                    )
                    self.assertEqual(
                        planned.data["evaluation_estimate"],
                        executed.data["evaluation_estimate"],
                    )
                    plan = executed.data["fidelity_plan"]
                    if strategy == "successive_halving":
                        self.assertEqual(
                            sum(item["candidates"] for item in plan), len(rows)
                        )
                    else:
                        self.assertEqual(
                            sum(
                                item["candidates"]
                                for bracket in plan["brackets"]
                                for item in bracket["rounds"]
                            ),
                            len(rows),
                        )

    def test_early_stop_across_successive_halving_rounds(self) -> None:
        images = self._make_image_dir("sh_early", 8)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 100, "step": 1}}
        }
        res = self._run(
            self._constant,
            image=str(images),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="successive_halving",
            max_evals=10,
            halving_rounds=3,
            reduction_factor=2.0,
            seed=1,
            early_stop_patience=1,
        )
        self.assertEqual(res.returncode, 0)
        rows = res.data["results"]
        self.assertLessEqual(len(rows), 10)
        # Plan is [5, 3, 2]; stopping after the full second round uses 8.
        self.assertEqual(len(rows), 8)
        self.assertTrue(res.data["early_stopped"])
        self.assertEqual(res.data["early_stop_reason"], "patience_exhausted")
        self.assertEqual(res.data["early_stop"]["metric"], "round_best_score")
        self.assertTrue(res.data["early_stopped_without_full_fidelity"])
        self.assertLess(res.data["best_fidelity"], 1.0)
        self.assertEqual(res.data["budget_remaining"], 10 - len(rows))

    def test_multi_fidelity_early_stop_disabled_completes_all_rounds(self) -> None:
        images = self._make_image_dir("sh_disabled", 8)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 100, "step": 1}}
        }
        res = self._run(
            self._constant,
            image=str(images),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="successive_halving",
            max_evals=10,
            halving_rounds=3,
            reduction_factor=2.0,
            seed=1,
            early_stop_patience=0,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.data["results"]), 10)
        self.assertFalse(res.data["early_stopped"])
        self.assertEqual(res.data["early_stop_reason"], "patience_disabled")
        self.assertEqual(res.data["best_fidelity"], 1.0)
        self.assertFalse(res.data["early_stopped_without_full_fidelity"])

    def test_early_stop_across_hyperband_brackets_keeps_full_fidelity_best(self) -> None:
        images = self._make_image_dir("hb_early", 8)
        schema = {
            "params": {"x": {"type": "int", "min": 0, "max": 100, "step": 1}}
        }
        res = self._run(
            self._constant,
            image=str(images),
            space_schema=schema,
            objective={"metric": "x", "goal": "minimize"},
            strategy="hyperband",
            max_evals=16,
            halving_rounds=3,
            reduction_factor=2.0,
            seed=1,
            early_stop_patience=3,
        )
        self.assertEqual(res.returncode, 0)
        rows = res.data["results"]
        self.assertLessEqual(len(rows), 16)
        self.assertTrue(res.data["early_stopped"])
        self.assertEqual(res.data["early_stop_reason"], "patience_exhausted")
        self.assertEqual(res.data["early_stop"]["bracket"], 1)
        # A full-fidelity candidate from the first bracket is still preferred.
        self.assertFalse(res.data["early_stopped_without_full_fidelity"])
        self.assertEqual(res.data["best_fidelity"], 1.0)
        self.assertEqual(res.data["best"]["images_evaluated"], 8)
        self.assertEqual(res.data["budget_remaining"], 16 - len(rows))

    def test_legacy_strategy_parity(self) -> None:
        space = {"a": ["1", "2", "3"], "b": ["x", "y"]}
        for strategy in ("grid", "random", "coordinate"):
            with self.subTest(strategy=strategy):
                expected = algo_dom._generate_candidates(
                    dict(space), strategy, 6, 7
                )
                res = self._run(
                    self._quadratic,
                    image=str(self.image),
                    space=dict(space),
                    objective={"metric": "x", "goal": "minimize"},
                    strategy=strategy,
                    max_evals=6,
                    seed=7,
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(
                    [row["params"] for row in res.data["results"]], expected
                )
                self.assertEqual(res.data["space_source"], "legacy")

    def test_space_and_space_schema_are_mutually_exclusive(self) -> None:
        with self.assertRaises(UsageError):
            self._run(
                self._quadratic,
                image=str(self.image),
                space={"x": ["1"]},
                space_schema={"params": {"x": {"type": "int", "min": 0, "max": 1}}},
                objective={"metric": "x", "goal": "minimize"},
            )
        with self.assertRaises(UsageError):
            self._run(
                self._quadratic,
                image=None,
                space={"x": ["1"]},
                objective={"metric": "x", "goal": "minimize"},
            )


if __name__ == "__main__":
    unittest.main()
