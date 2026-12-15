"""Pure-library statistics contracts for tuning experiments."""

from __future__ import annotations

import json
import math
import unittest

from vision_cli import experiment_stats


class SummaryTests(unittest.TestCase):
    def test_summary_fields_and_worst_case(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        lower = experiment_stats.summarize(values, lower_is_better=True)
        self.assertEqual(lower["count"], 5)
        self.assertEqual(lower["mean"], 3.0)
        self.assertEqual(lower["min"], 1.0)
        self.assertEqual(lower["max"], 5.0)
        self.assertEqual(lower["worst_case"], 5.0)
        self.assertIsNotNone(lower["p95"])
        self.assertAlmostEqual(lower["std"], math.sqrt(2.5), places=6)
        higher = experiment_stats.summarize(values, lower_is_better=False)
        self.assertEqual(higher["worst_case"], 1.0)
        json.dumps(lower, allow_nan=False)

    def test_median_mad_outlier_filtering(self) -> None:
        values = [1.0, 1.0, 1.0, 1.0, 100.0]
        summary = experiment_stats.summarize(values)
        self.assertEqual(summary["raw_count"], 5)
        self.assertEqual(summary["count"], 4)
        self.assertEqual(summary["outlier_count"], 1)
        self.assertEqual(summary["outliers_removed"], [100.0])
        self.assertEqual(summary["mean"], 1.0)
        median, mad = experiment_stats.median_mad(values)
        self.assertEqual(median, 1.0)
        self.assertEqual(mad, 0.0)

    def test_tiny_samples_are_not_filtered(self) -> None:
        values = [1.0, 100.0, 2.0]
        kept, removed = experiment_stats.filter_outliers(values, min_count=4)
        self.assertEqual(kept, values)
        self.assertEqual(removed, [])

    def test_percentile(self) -> None:
        self.assertEqual(experiment_stats.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertEqual(experiment_stats.percentile([5], 95), 5)
        self.assertIsNone(experiment_stats.percentile([], 95))


class BootstrapTests(unittest.TestCase):
    def test_bootstrap_mean_ci_is_deterministic(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        first = experiment_stats.bootstrap_mean_ci(values, seed=123, n_boot=500)
        second = experiment_stats.bootstrap_mean_ci(values, seed=123, n_boot=500)
        self.assertEqual(first, second)
        self.assertLessEqual(first["ci_low"], first["mean"])
        self.assertGreaterEqual(first["ci_high"], first["mean"])
        self.assertEqual(first["n_boot"], 500)

    def test_bootstrap_difference_is_deterministic_and_directional(self) -> None:
        baseline = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0]
        candidate = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0]
        first = experiment_stats.bootstrap_difference_ci(
            baseline, candidate, seed=7, n_boot=400, lower_is_better=True
        )
        second = experiment_stats.bootstrap_difference_ci(
            baseline, candidate, seed=7, n_boot=400, lower_is_better=True
        )
        self.assertEqual(first, second)
        self.assertAlmostEqual(first["difference"], -5.0, places=6)
        self.assertGreater(first["prob_better"], 0.95)
        self.assertLess(first["ci_high"], 0.0)


class SignificanceTests(unittest.TestCase):
    def test_welch_significant_and_degenerate_cases(self) -> None:
        baseline = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0]
        candidate = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0]
        welch = experiment_stats.welch_t_test(baseline, candidate)
        self.assertTrue(welch["defined"])
        self.assertLess(welch["p_value"], 0.001)

        # Zero variance: identical means -> p=1, different means -> p=0.
        same = experiment_stats.welch_t_test([5.0, 5.0], [5.0, 5.0])
        self.assertEqual(same["p_value"], 1.0)
        self.assertIsNone(same["t"])
        different = experiment_stats.welch_t_test([5.0, 5.0], [2.0, 2.0])
        self.assertEqual(different["p_value"], 0.0)
        self.assertIsNone(different["t"])

    def test_permutation_test_is_deterministic(self) -> None:
        baseline = [10.0, 10.1, 9.9, 10.0, 10.2, 9.8]
        candidate = [5.0, 5.1, 4.9, 5.0, 5.2, 4.8]
        first = experiment_stats.permutation_test(
            baseline, candidate, seed=3, n_permutations=500
        )
        second = experiment_stats.permutation_test(
            baseline, candidate, seed=3, n_permutations=500
        )
        self.assertEqual(first, second)
        self.assertGreaterEqual(first["p_value"], 0.0)
        self.assertLessEqual(first["p_value"], 1.0)
        self.assertEqual(first["n_permutations"], 500)

    def test_cohens_d_direction(self) -> None:
        baseline = [5.0, 5.0, 5.0, 5.0]
        candidate = [1.0, 1.0, 1.0, 1.0]
        # candidate - baseline is negative; with zero variance d is undefined.
        self.assertIsNone(experiment_stats.cohens_d(baseline, candidate))
        d = experiment_stats.cohens_d([10.0, 10.2, 9.8], [8.0, 8.2, 7.8])
        self.assertIsNotNone(d)
        self.assertLess(d, 0.0)


class VerdictTests(unittest.TestCase):
    def test_insufficient_data(self) -> None:
        empty = experiment_stats.compare_observations([], [1.0])
        self.assertEqual(empty["verdict"], "insufficient_data")
        self.assertEqual(empty["n"], {"baseline": 0, "candidate": 1})
        single = experiment_stats.compare_observations([1.0], [2.0])
        self.assertEqual(single["verdict"], "insufficient_data")

    def test_better_significant(self) -> None:
        baseline = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0, 10.3, 9.7]
        candidate = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0, 5.3, 4.7]
        data = experiment_stats.compare_observations(baseline, candidate)
        self.assertEqual(data["verdict"], "better_significant")
        self.assertLess(data["p_value"], 0.05)
        self.assertGreater(data["improvement"], 0.0)
        self.assertGreater(data["confidence"], 0.9)
        self.assertEqual(data["n"], {"baseline": 8, "candidate": 8})
        json.dumps(data, allow_nan=False)

    def test_worse(self) -> None:
        baseline = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0]
        candidate = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0]
        data = experiment_stats.compare_observations(baseline, candidate)
        self.assertEqual(data["verdict"], "worse")
        self.assertLess(data["improvement"], 0.0)

    def test_equal_and_better_not_significant(self) -> None:
        equal = experiment_stats.compare_observations(
            [1.0, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0]
        )
        self.assertEqual(equal["verdict"], "equal")

        baseline = [10.0, 9.0, 11.0, 10.0, 9.0, 11.0]
        candidate = [9.7, 8.7, 10.7, 9.7, 8.7, 10.7]
        data = experiment_stats.compare_observations(baseline, candidate)
        self.assertEqual(data["verdict"], "better_not_significant")
        self.assertGreater(data["p_value"], 0.05)
        self.assertGreater(data["improvement"], 0.0)

    def test_outlier_filtering_changes_the_used_count(self) -> None:
        baseline = [1.0, 1.0, 1.0, 1.0, 100.0]
        candidate = [0.5, 0.5, 0.5, 0.5, 0.5]
        data = experiment_stats.compare_observations(baseline, candidate)
        self.assertEqual(data["baseline"]["count"], 4)
        self.assertIn("outliers_removed", data["warnings"])
        self.assertIn("small_sample", data["warnings"])


if __name__ == "__main__":
    unittest.main()
