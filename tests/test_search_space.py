"""Tests for the typed/conditional parameter-space schema (no host, no deps)."""

from __future__ import annotations

import unittest

from vision_cli.errors import UsageError, ValidationError
from vision_cli.search_space import (
    E_CONDITION_CYCLE,
    E_CONDITION_UNKNOWN_PARAM,
    E_GRID_UNBOUNDED,
    E_PARAM_INACTIVE,
    E_PARAM_RANGE,
    E_PARAM_TYPE,
    E_PARAM_UNKNOWN,
    E_PARAM_VALUE,
    E_SPACE_TOO_LARGE,
    active_param_names,
    condition_holds,
    conditions_ok,
    expand_values,
    iter_values,
    legacy_to_schema,
    normalize_space,
    param_values,
    params_active,
    sample_candidates,
    sample_params,
    sample_value,
    schema_to_legacy,
    space_fingerprint,
    validate_params,
    validate_space,
)


def _conditional_space() -> dict:
    return {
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


class LegacyNormalizationTests(unittest.TestCase):
    def test_legacy_mapping_becomes_versioned_schema(self) -> None:
        schema = normalize_space({"beta": ["1", "2"], "alpha": ["a"]})
        self.assertEqual(schema["schema_version"], 1)
        self.assertEqual(schema["kind"], "vision_search_space")
        self.assertEqual(list(schema["params"]), ["alpha", "beta"])
        self.assertEqual(schema["params"]["alpha"]["type"], "categorical")
        self.assertEqual(schema["params"]["alpha"]["values"], ["a"])
        self.assertEqual(schema["conditions"], [])

    def test_legacy_values_are_filtered_and_deduped(self) -> None:
        schema = normalize_space({"x": ["a", "a", "", "  ", "b"]})
        self.assertEqual(schema["params"]["x"]["values"], ["a", "b"])

    def test_legacy_roundtrip(self) -> None:
        legacy = {"x": ["a", "b"], "y": ["0", "1"]}
        schema = legacy_to_schema(legacy)
        self.assertEqual(schema_to_legacy(schema), legacy)

    def test_empty_legacy_space_rejected(self) -> None:
        with self.assertRaises(UsageError):
            normalize_space({})


class TypedSpecTests(unittest.TestCase):
    def test_int_range_generates_discrete_values(self) -> None:
        schema = normalize_space(
            {"params": {"n": {"type": "int", "min": 0, "max": 10, "step": 5}}}
        )
        spec = schema["params"]["n"]
        self.assertFalse(spec["continuous"])
        self.assertEqual(spec["values"], ["0", "5", "10"])
        self.assertEqual(spec["min"], 0)
        self.assertEqual(spec["max"], 10)

    def test_float_range_generates_canonical_values(self) -> None:
        schema = normalize_space(
            {
                "params": {
                    "lr": {"type": "float", "min": 0, "max": 1, "step": 0.25}
                }
            }
        )
        self.assertEqual(
            schema["params"]["lr"]["values"],
            ["0", "0.25", "0.5", "0.75", "1"],
        )

    def test_continuous_float_is_sampleable_and_expandable(self) -> None:
        schema = normalize_space(
            {"params": {"lr": {"type": "float", "min": 0.0, "max": 1.0}}}
        )
        self.assertTrue(schema["params"]["lr"]["continuous"])
        self.assertIsNone(schema["params"]["lr"]["values"])
        samples = sample_candidates(schema, 5, seed=2)
        self.assertEqual(len(samples), 5)
        for candidate in samples:
            value = float(candidate["lr"])
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)

        # Default: 10 evenly spaced inclusive points instead of GRID_UNBOUNDED.
        default_grid = expand_values(schema)
        self.assertEqual(len(default_grid), 10)
        numbers = [float(item["lr"]) for item in default_grid]
        self.assertEqual(numbers[0], 0.0)
        self.assertEqual(numbers[-1], 1.0)
        self.assertEqual(numbers, sorted(numbers))
        self.assertEqual(list(iter_values(schema)), default_grid)

        five = expand_values(schema, continuous_points=5)
        self.assertEqual(
            [float(item["lr"]) for item in five],
            [0.0, 0.25, 0.5, 0.75, 1.0],
        )

        # Opting out restores the historical strict behaviour.
        with self.assertRaises(UsageError) as caught:
            expand_values(schema, continuous_points=None)
        self.assertEqual(caught.exception.code, E_GRID_UNBOUNDED)
        with self.assertRaises(UsageError):
            expand_values(schema, continuous_points=0)
        with self.assertRaises(UsageError):
            expand_values(schema, continuous_points=True)

    def test_bool_values_default_to_true_false(self) -> None:
        schema = normalize_space(
            {"params": {"enabled": {"type": "bool"}}}
        )
        self.assertEqual(schema["params"]["enabled"]["values"], ["true", "false"])

    def test_categorical_bool_values_are_canonicalised(self) -> None:
        schema = normalize_space(
            {"params": {"flag": {"type": "bool", "values": [True, False]}}}
        )
        self.assertEqual(schema["params"]["flag"]["values"], ["true", "false"])

    def test_defaults_validate_lazily(self) -> None:
        schema = normalize_space(
            {
                "params": {
                    "mode": {
                        "type": "categorical",
                        "values": ["a", "b"],
                        "default": "b",
                    },
                    "enabled": {"type": "bool", "default": True},
                }
            }
        )
        self.assertEqual(schema["params"]["mode"]["default"], "b")
        self.assertEqual(schema["params"]["enabled"]["default"], "true")
        report = validate_params(
            schema, {"mode": "a"}, apply_defaults=True
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["params"]["enabled"], "true")
        self.assertIn("enabled", report["applied_defaults"])

    def test_invalid_default_rejected(self) -> None:
        with self.assertRaises(UsageError):
            normalize_space(
                {
                    "params": {
                        "mode": {
                            "type": "categorical",
                            "values": ["a", "b"],
                            "default": "c",
                        }
                    }
                }
            )


class ConditionalSpaceTests(unittest.TestCase):
    def test_when_controls_expansion_and_activation(self) -> None:
        schema = _conditional_space()
        self.assertTrue(validate_space(schema)["ok"])
        values = expand_values(schema)
        self.assertEqual(len(values), 8)
        advanced = [item for item in values if item["mode"] == "advanced"]
        basic = [item for item in values if item["mode"] == "basic"]
        self.assertEqual(len(advanced), 6)
        self.assertEqual(len(basic), 2)
        for item in advanced:
            self.assertIn(item["threshold"], {"0", "5", "10"})
        for item in basic:
            self.assertNotIn("threshold", item)
        self.assertTrue(
            params_active(
                schema, {"mode": "advanced", "threshold": "5", "enabled": "true"}
            )
        )
        self.assertTrue(
            params_active(schema, {"mode": "basic", "enabled": "false"})
        )
        self.assertFalse(
            params_active(schema, {"mode": "basic", "threshold": "5", "enabled": "true"})
        )
        self.assertEqual(
            active_param_names(schema, {"mode": "basic", "enabled": "true"}),
            ["enabled", "mode"],
        )

    def test_sampling_respects_conditions(self) -> None:
        schema = _conditional_space()
        candidates = sample_candidates(schema, 50, seed=7)
        self.assertEqual(len(candidates), 8)
        self.assertEqual(len({tuple(sorted(item.items())) for item in candidates}), 8)
        for candidate in candidates:
            report = validate_params(schema, candidate)
            self.assertTrue(report["ok"], report)
            if candidate["mode"] == "basic":
                self.assertNotIn("threshold", candidate)
            else:
                self.assertIn("threshold", candidate)

    def test_global_condition_filters_grid(self) -> None:
        schema = _conditional_space()
        schema["conditions"] = [
            {
                "name": "advanced_needs_threshold",
                "when": {
                    "any": [
                        {"param": "mode", "op": "==", "value": "basic"},
                        {"param": "threshold", "op": ">=", "value": 5},
                    ]
                },
            }
        ]
        values = expand_values(schema)
        self.assertEqual(len(values), 6)
        for item in values:
            if item["mode"] == "advanced":
                self.assertGreaterEqual(int(item["threshold"]), 5)
        self.assertFalse(
            conditions_ok(
                schema,
                {"mode": "advanced", "threshold": "0", "enabled": "true"},
            )
        )

    def test_condition_tree_operators(self) -> None:
        condition = {
            "all": [
                {"param": "mode", "op": "==", "value": "advanced"},
                {
                    "not": {
                        "param": "threshold",
                        "op": "in",
                        "value": ["0", "1"],
                    }
                },
            ]
        }
        self.assertTrue(
            condition_holds(
                condition, {"mode": "advanced", "threshold": "5"}
            )
        )
        self.assertFalse(
            condition_holds(
                condition, {"mode": "advanced", "threshold": "1"}
            )
        )
        self.assertFalse(condition_holds(condition, {"mode": "basic"}))

    def test_inactive_parameters_are_rejected(self) -> None:
        schema = _conditional_space()
        with self.assertRaises(ValidationError) as caught:
            validate_params(
                schema,
                {"mode": "basic", "threshold": "5", "enabled": "true"},
            )
        self.assertEqual(caught.exception.code, E_PARAM_INACTIVE)

    def test_cycle_and_unknown_reference_are_rejected(self) -> None:
        cycle = {
            "params": {
                "a": {
                    "type": "categorical",
                    "values": ["1", "2"],
                    "when": {"param": "b", "op": "==", "value": "1"},
                },
                "b": {
                    "type": "categorical",
                    "values": ["1", "2"],
                    "when": {"param": "a", "op": "==", "value": "1"},
                },
            }
        }
        with self.assertRaises(ValidationError) as caught:
            validate_space(cycle)
        self.assertEqual(caught.exception.code, E_CONDITION_CYCLE)

        unknown = {
            "params": {
                "a": {
                    "type": "categorical",
                    "values": ["1"],
                    "when": {"param": "missing", "op": "==", "value": "1"},
                }
            }
        }
        with self.assertRaises(ValidationError) as caught:
            validate_space(unknown)
        self.assertEqual(caught.exception.code, E_CONDITION_UNKNOWN_PARAM)


class GridAndValueValidationTests(unittest.TestCase):
    def test_expand_values_and_max_guard(self) -> None:
        schema = normalize_space(
            {"params": {"n": {"type": "int", "min": 0, "max": 10}}}
        )
        self.assertEqual(len(expand_values(schema)), 11)
        with self.assertRaises(UsageError) as caught:
            expand_values(schema, max_values=5)
        self.assertEqual(caught.exception.code, E_SPACE_TOO_LARGE)
        lazy = list(iter_values(schema))
        self.assertEqual(lazy, expand_values(schema))

    def test_sample_params_is_deterministic_for_seed(self) -> None:
        space = {"a": ["1", "2", "3"], "b": ["x", "y"]}
        import random

        first = sample_params(space, random.Random(9))
        second = sample_params(space, random.Random(9))
        self.assertEqual(first, second)
        self.assertIn(first["a"], {"1", "2", "3"})
        self.assertIn(first["b"], {"x", "y"})

    def test_sample_value_bool_and_categorical(self) -> None:
        import random

        schema = normalize_space(
            {
                "params": {
                    "flag": {"type": "bool"},
                    "kind": {"type": "categorical", "values": ["a", "b"]},
                }
            }
        )
        rng = random.Random(0)
        for _ in range(20):
            self.assertIn(sample_value(schema["params"]["flag"], rng), {"true", "false"})
            self.assertIn(sample_value(schema["params"]["kind"], rng), {"a", "b"})

    def test_validate_params_types_ranges_unknown(self) -> None:
        schema = normalize_space(
            {
                "params": {
                    "n": {"type": "int", "min": 0, "max": 10, "step": 5},
                    "kind": {"type": "categorical", "values": ["a", "b"]},
                    "enabled": {"type": "bool"},
                }
            }
        )
        ok = validate_params(
            schema, {"n": "5", "kind": "a", "enabled": "yes"}
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["params"]["enabled"], "true")

        with self.assertRaises(ValidationError) as caught:
            validate_params(
                schema, {"n": "abc", "kind": "a", "enabled": "true"}
            )
        self.assertEqual(caught.exception.code, E_PARAM_TYPE)
        with self.assertRaises(ValidationError) as caught:
            validate_params(
                schema, {"n": "11", "kind": "a", "enabled": "true"}
            )
        self.assertEqual(caught.exception.code, E_PARAM_RANGE)
        with self.assertRaises(ValidationError) as caught:
            validate_params(
                schema, {"n": "5", "kind": "c", "enabled": "true"}
            )
        self.assertEqual(caught.exception.code, E_PARAM_VALUE)
        with self.assertRaises(ValidationError) as caught:
            validate_params(
                schema,
                {"n": "5", "kind": "a", "enabled": "true", "extra": "x"},
            )
        self.assertEqual(caught.exception.code, E_PARAM_UNKNOWN)
        with self.assertRaises(ValidationError) as caught:
            validate_params(schema, {"n": "5", "kind": "a"})
        self.assertEqual(caught.exception.code, "PARAM_MISSING")

    def test_param_values_and_unbounded(self) -> None:
        schema = normalize_space(
            {"params": {"n": {"type": "int", "min": 0, "max": 2}}}
        )
        self.assertEqual(param_values(schema, "n"), ["0", "1", "2"])
        continuous = normalize_space(
            {"params": {"x": {"type": "float", "min": 0, "max": 1}}}
        )
        with self.assertRaises(UsageError) as caught:
            param_values(continuous, "x")
        self.assertEqual(caught.exception.code, E_GRID_UNBOUNDED)


class PointsSpecTests(unittest.TestCase):
    def test_int_points_are_inclusive_and_rounded(self) -> None:
        schema = normalize_space(
            {"params": {"n": {"type": "int", "min": 0, "max": 10, "points": 4}}}
        )
        spec = schema["params"]["n"]
        self.assertFalse(spec["continuous"])
        self.assertIsNone(spec["step"])
        self.assertEqual(spec["points"], 4)
        self.assertEqual(spec["values"], ["0", "3", "7", "10"])
        # Endpoints are exactly min/max and grid expansion works.
        expected = [{"n": value} for value in ["0", "3", "7", "10"]]
        self.assertEqual(expand_values(schema), expected)

    def test_float_points_are_inclusive_and_canonical(self) -> None:
        schema = normalize_space(
            {"params": {"lr": {"type": "float", "min": 0.0, "max": 1.0, "points": 5}}}
        )
        self.assertEqual(
            schema["params"]["lr"]["values"],
            ["0", "0.25", "0.5", "0.75", "1"],
        )
        grid = expand_values(schema)
        self.assertEqual(len(grid), 5)
        self.assertEqual(float(grid[0]["lr"]), 0.0)
        self.assertEqual(float(grid[-1]["lr"]), 1.0)

    def test_grid_points_alias_matches_points(self) -> None:
        with_points = normalize_space(
            {"params": {"x": {"type": "float", "min": 1.0, "max": 10.0, "points": 3}}}
        )
        with_alias = normalize_space(
            {"params": {"x": {"type": "float", "min": 1.0, "max": 10.0, "grid_points": 3}}}
        )
        self.assertEqual(with_points, with_alias)
        self.assertNotIn("grid_points", with_alias["params"]["x"])
        self.assertEqual(
            space_fingerprint(with_points), space_fingerprint(with_alias)
        )

    def test_points_conflicts_and_invalid_counts(self) -> None:
        with self.assertRaises(UsageError):
            normalize_space(
                {
                    "params": {
                        "x": {"type": "float", "min": 0, "max": 1, "step": 0.1, "points": 5}
                    }
                }
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "int", "values": [1, 2], "points": 3}}}
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "float", "min": 0, "max": 1, "points": 0}}}
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {
                    "params": {
                        "x": {
                            "type": "float",
                            "min": 0,
                            "max": 1,
                            "points": 3,
                            "grid_points": 4,
                        }
                    }
                }
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "categorical", "values": ["a"], "points": 2}}}
            )

    def test_log_scale_hint_is_normalised_and_fingerprinted(self) -> None:
        base = {
            "params": {
                "x": {"type": "float", "min": 1.0, "max": 1000.0, "points": 3}
            }
        }
        logged = {
            "params": {
                "x": {
                    "type": "float",
                    "min": 1.0,
                    "max": 1000.0,
                    "points": 3,
                    "log_scale": True,
                }
            }
        }
        schema = normalize_space(logged)
        self.assertTrue(schema["params"]["x"]["log_scale"])
        self.assertNotEqual(space_fingerprint(base), space_fingerprint(logged))
        self.assertEqual(space_fingerprint(logged), space_fingerprint(schema))
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "categorical", "values": ["a"], "log_scale": True}}}
            )

    def test_points_schema_roundtrip_and_normalisation_idempotent(self) -> None:
        schema = normalize_space(
            {"params": {"x": {"type": "float", "min": 0.0, "max": 1.0, "points": 3}}}
        )
        self.assertEqual(normalize_space(schema), schema)
        self.assertEqual(
            schema_to_legacy(schema), {"x": ["0", "0.5", "1"]}
        )
        self.assertEqual(space_fingerprint(schema), space_fingerprint(normalize_space(schema)))

    def test_continuous_points_respects_conditions(self) -> None:
        schema = {
            "params": {
                "mode": {"type": "categorical", "values": ["basic", "advanced"]},
                "lr": {
                    "type": "float",
                    "min": 0.0,
                    "max": 1.0,
                    "when": {"param": "mode", "op": "==", "value": "advanced"},
                },
            }
        }
        grid = expand_values(schema, continuous_points=3)
        self.assertEqual(len(grid), 4)  # 1 basic + 3 advanced grid points
        advanced = [item for item in grid if item["mode"] == "advanced"]
        self.assertEqual(
            [item["lr"] for item in advanced], ["0", "0.5", "1"]
        )
        self.assertNotIn("lr", [item for item in grid if item["mode"] == "basic"][0])


class FingerprintAndSchemaErrorTests(unittest.TestCase):
    def test_fingerprint_deterministic_and_equivalent(self) -> None:
        legacy = {"x": ["a", "b"], "y": ["1", "2"]}
        schema = {
            "params": {
                "x": {"type": "categorical", "values": ["a", "b"]},
                "y": {"type": "categorical", "values": ["1", "2"]},
            }
        }
        first = space_fingerprint(legacy)
        self.assertEqual(first, space_fingerprint(legacy))
        self.assertEqual(first, space_fingerprint(schema))
        changed = {
            "params": {
                "x": {"type": "categorical", "values": ["a", "c"]},
                "y": {"type": "categorical", "values": ["1", "2"]},
            }
        }
        self.assertNotEqual(first, space_fingerprint(changed))

    def test_descriptions_are_part_of_the_fingerprint(self) -> None:
        base = {
            "params": {
                "x": {
                    "type": "categorical",
                    "values": ["a", "b"],
                }
            }
        }
        described = {
            "params": {
                "x": {
                    "type": "categorical",
                    "values": ["a", "b"],
                    "description": "x axis",
                }
            }
        }
        self.assertNotEqual(space_fingerprint(base), space_fingerprint(described))

    def test_invalid_schema_shapes(self) -> None:
        with self.assertRaises(UsageError):
            normalize_space({"schema_version": 99, "params": {}})
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "number", "values": [1]}}}
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "int", "min": 5, "max": 1}}}
            )
        with self.assertRaises(UsageError):
            normalize_space(
                {"params": {"x": {"type": "categorical", "values": []}}}
            )


if __name__ == "__main__":
    unittest.main()
