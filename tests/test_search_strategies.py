"""Tests for adaptive search strategies (deterministic, no host, no numpy)."""

from __future__ import annotations

import math
import unittest

from vision_cli.domains.algo import _generate_candidates
from vision_cli.errors import UsageError
from vision_cli.search_space import validate_params
from vision_cli.search_strategies import (
    CoordinateSuggester,
    EvolutionSuggester,
    GPSuggester,
    GridSuggester,
    RandomSuggester,
    TPESuggester,
    create_suggester,
    hyperband_plan,
    should_early_stop,
    successive_halving_plan,
)


class LegacyParityTests(unittest.TestCase):
    space = {"alpha": ["a", "b", "c"], "beta": ["0", "1", "2"]}

    def test_grid_matches_legacy(self) -> None:
        expected = _generate_candidates(dict(self.space), "grid", 6, 0)
        actual = GridSuggester(self.space).suggest([], 6)
        self.assertEqual(actual, expected)

    def test_random_matches_legacy(self) -> None:
        expected = _generate_candidates(dict(self.space), "random", 8, 7)
        actual = RandomSuggester(self.space, seed=7).suggest([], 8)
        self.assertEqual(actual, expected)

    def test_coordinate_matches_legacy_stream(self) -> None:
        expected = _generate_candidates(dict(self.space), "coordinate", 9, 0)
        actual = CoordinateSuggester(self.space).suggest([], 9)
        self.assertEqual(actual, expected)
        # The legacy stream repeats round two; parity keeps that behaviour for
        # an empty history.  A guided run (history present) is unique.
        self.assertEqual(len(actual), 9)

    def test_determinism(self) -> None:
        first = RandomSuggester(self.space, seed=3).suggest([], 5)
        second = RandomSuggester(self.space, seed=3).suggest([], 5)
        self.assertEqual(first, second)
        self.assertEqual(
            GridSuggester(self.space).suggest([], 4),
            GridSuggester(self.space).suggest([], 4),
        )

    def test_guided_coordinate_is_valid_and_unique(self) -> None:
        history = [
            {
                "params": {"alpha": "a", "beta": "0"},
                "score": 1.0,
                "status": "ok",
            },
            {
                "params": {"alpha": "b", "beta": "1"},
                "score": 0.5,
                "status": "ok",
            },
        ]
        # The best history point has four one-axis neighbours in a 3x3 space.
        suggestions = CoordinateSuggester(self.space, seed=2).suggest(history, 4)
        self.assertEqual(len(suggestions), 4)
        keys = {tuple(sorted(item.items())) for item in suggestions}
        self.assertEqual(len(keys), len(suggestions))
        for candidate in suggestions:
            self.assertTrue(validate_params(self.space, candidate)["ok"])


class ConditionalStrategyTests(unittest.TestCase):
    space = {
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

    def test_grid_and_random_only_emit_active_parameters(self) -> None:
        grid = GridSuggester(self.space).suggest([], 20)
        self.assertEqual(len(grid), 8)
        for candidate in grid:
            self.assertTrue(validate_params(self.space, candidate)["ok"])
            if candidate["mode"] == "basic":
                self.assertNotIn("threshold", candidate)
            else:
                self.assertIn("threshold", candidate)

        random_suggestions = RandomSuggester(self.space, seed=4).suggest([], 20)
        self.assertEqual(len(random_suggestions), 8)
        for candidate in random_suggestions:
            self.assertTrue(validate_params(self.space, candidate)["ok"])

    def test_coordinate_conditional_start_is_valid(self) -> None:
        suggestions = CoordinateSuggester(self.space, seed=1).suggest([], 10)
        self.assertGreaterEqual(len(suggestions), 1)
        keys = {tuple(sorted(item.items())) for item in suggestions}
        self.assertEqual(len(keys), len(suggestions))
        for candidate in suggestions:
            self.assertTrue(validate_params(self.space, candidate)["ok"])


class TPEImprovementTests(unittest.TestCase):
    def _objective(self, params: dict[str, str]) -> float:
        x = float(params["x"])
        y = float(params["y"])
        return (x - 3.2) ** 2 + (y - 7.6) ** 2

    def _run(self, suggester, budget: int) -> list[dict]:
        history: list[dict] = []
        for _ in range(budget):
            suggestion = suggester.suggest(history, 1)[0]
            history.append(
                {
                    "params": suggestion,
                    "score": self._objective(suggestion),
                    "status": "ok",
                }
            )
        return history

    def test_tpe_beats_random_on_synthetic_2d_objective(self) -> None:
        space = {
            "params": {
                "x": {"type": "int", "min": 0, "max": 15, "step": 1},
                "y": {"type": "int", "min": 0, "max": 15, "step": 1},
            }
        }
        budget = 40
        tpe_history = self._run(
            TPESuggester(space, seed=1, n_startup=8, gamma=0.25), budget
        )
        random_history = self._run(
            RandomSuggester(space, seed=1), budget
        )
        tpe_best = min(row["score"] for row in tpe_history)
        random_best = min(row["score"] for row in random_history)
        self.assertLess(tpe_best, random_best)
        # The optimum on the grid is (3, 8): 0.04 + 0.16 = 0.20.
        self.assertLessEqual(tpe_best, 1.0)

    def test_tpe_is_deterministic_and_history_tolerant(self) -> None:
        space = {"a": ["1", "2", "3"], "b": ["x", "y", "z"]}
        history = [
            {"params": {"a": "1", "b": "x"}, "score": 0.1, "status": "ok"},
            {"params": {"a": "2", "b": "y"}, "score": 0.2, "status": "ok"},
            {"params": {"a": "3", "b": "z"}, "score": 0.3, "status": "ok"},
            {"params": {"a": "1", "b": "y"}, "score": None, "status": "ok"},
            {"params": {"a": "2", "b": "z"}, "score": 9.0, "status": "failed"},
            {"params": None, "score": 1.0, "status": "ok"},
            "not-a-row",
        ]
        first = TPESuggester(space, seed=4, n_startup=2).suggest(history, 3)
        second = TPESuggester(space, seed=4, n_startup=2).suggest(history, 3)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 3)
        for candidate in first:
            self.assertTrue(validate_params(space, candidate)["ok"])


class TPELogScaleTests(unittest.TestCase):
    space = {"params": {"x": {"type": "float", "min": 0.001, "max": 1000.0}}}

    def _objective(self, params: dict[str, str]) -> float:
        return abs(math.log10(float(params["x"])) - 0.5)

    def _run(self, suggester, budget: int) -> list[dict]:
        history: list[dict] = []
        for _ in range(budget):
            suggestion = suggester.suggest(history, 1)[0]
            history.append(
                {
                    "params": suggestion,
                    "score": self._objective(suggestion),
                    "status": "ok",
                }
            )
        return history

    def test_log_scale_beats_random_on_wide_range(self) -> None:
        budget = 40
        tpe_history = self._run(
            TPESuggester(self.space, seed=1, n_startup=8), budget
        )
        random_history = self._run(RandomSuggester(self.space, seed=1), budget)
        tpe_best = min(row["score"] for row in tpe_history)
        random_best = min(row["score"] for row in random_history)
        self.assertLess(tpe_best, random_best)
        self.assertLessEqual(tpe_best, 0.05)

    def test_kwargs_are_exposed_and_deterministic(self) -> None:
        from vision_cli.search_strategies import create_suggester as factory

        first = factory(
            self.space,
            "tpe",
            seed=3,
            gamma=0.3,
            n_startup=4,
            n_candidates=12,
            prior=0.25,
            log_scale=True,
        )
        self.assertIsInstance(first, TPESuggester)
        self.assertEqual(first.gamma, 0.3)
        self.assertEqual(first.n_startup, 4)
        self.assertEqual(first.n_candidates, 12)
        self.assertEqual(first.prior, 0.25)
        self.assertTrue(first.log_scale)

        def collect(seed: int) -> list[dict[str, str]]:
            suggester = factory(
                self.space,
                "tpe",
                seed=seed,
                gamma=0.3,
                n_startup=4,
                n_candidates=12,
                prior=0.25,
                log_scale=True,
            )
            history: list[dict] = []
            for _ in range(8):
                suggestion = suggester.suggest(history, 1)[0]
                history.append(
                    {
                        "params": suggestion,
                        "score": self._objective(suggestion),
                        "status": "ok",
                    }
                )
            return [row["params"] for row in history]

        self.assertEqual(collect(3), collect(3))

    def test_bandwidth_avoids_degenerate_sampling(self) -> None:
        # Every observation sits on the same continuous value: the kernel must
        # still explore instead of collapsing to a point mass.
        history = [
            {"params": {"x": "0.5"}, "score": 0.1, "status": "ok"}
            for _ in range(6)
        ]
        suggestions = TPESuggester(self.space, seed=2, n_startup=2).suggest(
            history, 5
        )
        self.assertEqual(len(suggestions), 5)
        self.assertGreater(len({item["x"] for item in suggestions}), 1)
        for candidate in suggestions:
            value = float(candidate["x"])
            self.assertGreaterEqual(value, 0.001)
            self.assertLessEqual(value, 1000.0)


class GPSuggesterTests(unittest.TestCase):
    space = {
        "params": {
            "x": {"type": "float", "min": 0.0, "max": 1.0},
            "y": {"type": "float", "min": 0.0, "max": 1.0},
        }
    }

    def _objective(self, params: dict[str, str]) -> float:
        return (float(params["x"]) - 0.3) ** 2 + (float(params["y"]) - 0.7) ** 2

    def _run(self, suggester, budget: int) -> list[dict]:
        history: list[dict] = []
        for _ in range(budget):
            suggestion = suggester.suggest(history, 1)[0]
            history.append(
                {
                    "params": suggestion,
                    "score": self._objective(suggestion),
                    "status": "ok",
                }
            )
        return history

    def test_gp_beats_random_on_smooth_2d_objective(self) -> None:
        budget = 30
        gp_history = self._run(GPSuggester(self.space, seed=1), budget)
        random_history = self._run(RandomSuggester(self.space, seed=1), budget)
        gp_best = min(row["score"] for row in gp_history)
        random_best = min(row["score"] for row in random_history)
        self.assertLess(gp_best, random_best)
        self.assertLess(gp_best, 0.01)

    def test_gp_is_deterministic(self) -> None:
        first = self._run(GPSuggester(self.space, seed=5), 12)
        second = self._run(GPSuggester(self.space, seed=5), 12)
        self.assertEqual(first, second)
        # Replaying the same history on two fresh instances is identical too.
        history = first[:6]
        self.assertEqual(
            GPSuggester(self.space, seed=9).suggest(history, 2),
            GPSuggester(self.space, seed=9).suggest(history, 2),
        )

    def test_conditional_space_falls_back_to_tpe(self) -> None:
        space = {
            "params": {
                "mode": {"type": "categorical", "values": ["basic", "advanced"]},
                "threshold": {
                    "type": "int",
                    "min": 0,
                    "max": 10,
                    "step": 5,
                    "when": {"param": "mode", "op": "==", "value": "advanced"},
                },
            }
        }
        suggester = GPSuggester(space, seed=1)
        self.assertFalse(suggester.enabled)
        self.assertEqual(suggester.fallback_reason, "conditional")
        suggestions = suggester.suggest([], 4)
        self.assertEqual(len(suggestions), 4)
        for candidate in suggestions:
            self.assertTrue(validate_params(space, candidate)["ok"])

    def test_high_cardinality_falls_back(self) -> None:
        space = {
            "params": {
                "kind": {
                    "type": "categorical",
                    "values": [str(index) for index in range(20)],
                }
            }
        }
        suggester = GPSuggester(space, seed=1)
        self.assertFalse(suggester.enabled)
        self.assertEqual(suggester.fallback_reason, "high_cardinality")
        suggestions = suggester.suggest([], 3)
        self.assertEqual(len(suggestions), 3)
        for candidate in suggestions:
            self.assertTrue(validate_params(space, candidate)["ok"])

    def test_startup_fallback_ignores_failed_rows(self) -> None:
        space = {"params": {"x": {"type": "float", "min": 0.0, "max": 1.0}}}
        history = [
            {"params": {"x": "0.4"}, "score": None, "status": "ok"},
            {"params": {"x": "0.5"}, "score": 9.0, "status": "failed"},
            {"params": None, "score": 1.0, "status": "ok"},
            "not-a-row",
            {"params": {"x": "0.3"}, "score": 0.01, "status": "ok"},
        ]
        suggester = GPSuggester(space, seed=3, n_startup=6)
        self.assertTrue(suggester.enabled)
        suggestions = suggester.suggest(history, 2)
        self.assertEqual(len(suggestions), 2)
        self.assertEqual(suggester.last_fallback_reason, "startup")
        for candidate in suggestions:
            self.assertTrue(validate_params(space, candidate)["ok"])

    def test_mixed_numeric_bool_categorical_space(self) -> None:
        space = {
            "params": {
                "kind": {"type": "categorical", "values": ["a", "b", "c"]},
                "enabled": {"type": "bool"},
                "x": {"type": "float", "min": 0.0, "max": 1.0},
            }
        }
        suggester = GPSuggester(space, seed=2)
        self.assertTrue(suggester.enabled)
        history: list[dict] = []
        for _ in range(12):
            candidate = suggester.suggest(history, 1)[0]
            self.assertTrue(validate_params(space, candidate)["ok"])
            history.append(
                {
                    "params": candidate,
                    "score": (float(candidate["x"]) - 0.25) ** 2,
                    "status": "ok",
                }
            )
        self.assertEqual(len(history), 12)

    def test_factory_registers_gp(self) -> None:
        self.assertIsInstance(
            create_suggester(self.space, "gp", seed=1), GPSuggester
        )
        with self.assertRaises(UsageError):
            GPSuggester(self.space, acquisition="unknown")


class EvolutionTests(unittest.TestCase):
    def test_children_are_valid_unique_and_new(self) -> None:
        space = {"x": ["0", "1", "2"], "y": ["a", "b", "c", "d"]}
        history = [
            {
                "params": {"x": "0", "y": "a"},
                "score": 1.0,
                "status": "ok",
            },
            {
                "params": {"x": "1", "y": "b"},
                "score": 0.5,
                "status": "ok",
            },
            {
                "params": {"x": "2", "y": "c"},
                "score": 0.75,
                "status": "ok",
            },
            {
                "params": {"x": "0", "y": "d"},
                "score": 2.0,
                "status": "ok",
            },
        ]
        suggester = EvolutionSuggester(
            space, seed=5, mutation_rate=0.5, crossover_rate=0.5
        )
        children = suggester.suggest(history, 5)
        self.assertEqual(len(children), 5)
        seen = {tuple(sorted(item["params"].items())) for item in history}
        keys = {tuple(sorted(item.items())) for item in children}
        self.assertEqual(len(keys), len(children))
        self.assertFalse(keys & seen)
        for child in children:
            self.assertTrue(validate_params(space, child)["ok"])

    def test_empty_history_falls_back_to_random(self) -> None:
        space = {"x": ["0", "1", "2"]}
        children = EvolutionSuggester(space, seed=1).suggest([], 3)
        self.assertEqual(len(children), 3)
        self.assertEqual(len({item["x"] for item in children}), 3)

    def test_evolution_is_deterministic(self) -> None:
        space = {"x": ["0", "1", "2"], "y": ["a", "b", "c", "d"]}
        history = [
            {"params": {"x": "0", "y": "a"}, "score": 1.0, "status": "ok"},
            {"params": {"x": "1", "y": "b"}, "score": 0.5, "status": "ok"},
        ]
        first = EvolutionSuggester(space, seed=9).suggest(history, 4)
        second = EvolutionSuggester(space, seed=9).suggest(history, 4)
        self.assertEqual(first, second)


class EarlyStopTests(unittest.TestCase):
    def test_no_valid_evaluations(self) -> None:
        result = should_early_stop(
            [{"params": {}, "score": None, "status": "failed"}], patience=2
        )
        self.assertFalse(result["stop"])
        self.assertEqual(result["reason"], "no_valid_evaluations")
        self.assertIsNone(result["best_score"])
        self.assertEqual(result["invalid_evaluations"], 1)

    def test_patience_disabled(self) -> None:
        result = should_early_stop(
            [{"score": 1.0, "status": "ok"}], patience=0
        )
        self.assertFalse(result["stop"])
        self.assertEqual(result["reason"], "patience_disabled")

    def test_lower_is_better_patience_exhausted(self) -> None:
        history = [
            {"score": score, "status": "ok"}
            for score in (5.0, 4.0, 3.0, 3.0, 3.0)
        ]
        result = should_early_stop(
            history, patience=2, lower_is_better=True
        )
        self.assertTrue(result["stop"])
        self.assertEqual(result["reason"], "patience_exhausted")
        self.assertEqual(result["best_score"], 3.0)
        self.assertEqual(result["no_improvement"], 2)

    def test_higher_is_better_and_min_delta(self) -> None:
        history = [
            {"score": score, "status": "ok"}
            for score in (1.0, 2.0, 2.0)
        ]
        result = should_early_stop(
            history, patience=1, lower_is_better=False
        )
        self.assertTrue(result["stop"])
        self.assertEqual(result["best_score"], 2.0)

        result = should_early_stop(
            [
                {"score": 3.0, "status": "ok"},
                {"score": 2.5, "status": "ok"},
            ],
            patience=1,
            min_delta=0.6,
        )
        self.assertTrue(result["stop"])
        self.assertEqual(result["no_improvement"], 1)

    def test_failed_rows_do_not_win(self) -> None:
        history = [
            {"score": 1.0, "status": "ok"},
            {"score": 0.0, "status": "failed"},
            {"score": 1.0, "status": "ok"},
        ]
        result = should_early_stop(history, patience=1)
        self.assertEqual(result["best_score"], 1.0)
        self.assertEqual(result["invalid_evaluations"], 1)
        self.assertTrue(result["stop"])


class MultiFidelityPlanTests(unittest.TestCase):
    def test_successive_halving_default_plan(self) -> None:
        plan = successive_halving_plan(100, rounds=3, reduction_factor=2)
        self.assertEqual([item["candidates"] for item in plan], [100, 50, 25])
        self.assertEqual([item["keep"] for item in plan], [50, 25, 1])
        self.assertEqual(
            [item["fidelity"] for item in plan], [0.25, 0.5, 1.0]
        )
        self.assertEqual(
            [item["fidelity_fraction"] for item in plan], [0.25, 0.5, 1.0]
        )
        fidelities = [item["fidelity"] for item in plan]
        self.assertEqual(fidelities, sorted(fidelities))

    def test_successive_halving_custom_image_levels(self) -> None:
        plan = successive_halving_plan(
            9, rounds=3, fidelity_levels=[8, 16, 32]
        )
        self.assertEqual([item["fidelity"] for item in plan], [8.0, 16.0, 32.0])
        self.assertEqual(
            [item["fidelity_fraction"] for item in plan], [0.25, 0.5, 1.0]
        )
        self.assertEqual([item["candidates"] for item in plan], [9, 5, 3])

    def test_successive_halving_rejects_bad_levels(self) -> None:
        with self.assertRaises(UsageError):
            successive_halving_plan(10, rounds=3, fidelity_levels=[4, 2, 1])
        with self.assertRaises(UsageError):
            successive_halving_plan(10, rounds=2, fidelity_levels=[1])

    def test_hyperband_structure(self) -> None:
        plan = hyperband_plan(max_resources=81, eta=3, min_resource=1)
        self.assertEqual(plan["kind"], "hyperband")
        self.assertEqual(plan["s_max"], 4)
        self.assertEqual(len(plan["brackets"]), 5)
        for bracket in plan["brackets"]:
            rounds = bracket["rounds"]
            candidates = [item["candidates"] for item in rounds]
            self.assertEqual(candidates, sorted(candidates, reverse=True))
            fidelities = [item["fidelity"] for item in rounds]
            self.assertEqual(fidelities, sorted(fidelities))
            self.assertEqual(rounds[-1]["fidelity"], 81)


class FactoryTests(unittest.TestCase):
    def test_create_suggester(self) -> None:
        self.assertIsInstance(create_suggester({"x": ["1"]}), GridSuggester)
        self.assertIsInstance(
            create_suggester({"x": ["1"]}, "random", seed=1),
            RandomSuggester,
        )
        self.assertIsInstance(
            create_suggester({"x": ["1", "2"]}, "tpe"), TPESuggester
        )
        with self.assertRaises(UsageError):
            create_suggester({"x": ["1"]}, "unknown")


if __name__ == "__main__":
    unittest.main()
