"""Conservative apply-decision contracts (no host, no scipy)."""

from __future__ import annotations

import json
import unittest

from vision_cli import experiment_decision

SIGNIFICANT_BETTER_BASELINE = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0, 10.3, 9.7]
SIGNIFICANT_BETTER_CANDIDATE = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0, 5.3, 4.7]
NOT_SIGNIFICANT_BASELINE = [10.0, 9.0, 11.0, 10.0, 9.0, 11.0]
NOT_SIGNIFICANT_CANDIDATE = [9.7, 8.7, 10.7, 9.7, 8.7, 10.7]


class DecisionRuleTests(unittest.TestCase):
    def test_significant_better_applies(self) -> None:
        data = experiment_decision.decide(
            SIGNIFICANT_BETTER_BASELINE, SIGNIFICANT_BETTER_CANDIDATE
        )
        self.assertTrue(data["should_apply"])
        self.assertEqual(data["decision"], "apply")
        self.assertEqual(data["verdict"], "better_significant")
        self.assertGreater(data["confidence"], 0.9)
        self.assertEqual(data["risk"]["level"], "low")
        self.assertTrue(data["reasons"])
        json.dumps(data, ensure_ascii=False, allow_nan=False)

    def test_not_significant_does_not_apply(self) -> None:
        data = experiment_decision.decide(
            NOT_SIGNIFICANT_BASELINE, NOT_SIGNIFICANT_CANDIDATE
        )
        self.assertFalse(data["should_apply"])
        self.assertEqual(data["decision"], "do_not_apply")
        self.assertEqual(data["verdict"], "better_not_significant")

    def test_not_significant_can_apply_without_requirement(self) -> None:
        data = experiment_decision.decide(
            NOT_SIGNIFICANT_BASELINE,
            NOT_SIGNIFICANT_CANDIDATE,
            require_significance=False,
        )
        self.assertTrue(data["should_apply"])
        self.assertEqual(data["decision"], "apply")

    def test_worse_does_not_apply(self) -> None:
        data = experiment_decision.decide(
            SIGNIFICANT_BETTER_CANDIDATE, SIGNIFICANT_BETTER_BASELINE
        )
        self.assertFalse(data["should_apply"])
        self.assertEqual(data["verdict"], "worse")

    def test_equal_does_not_apply(self) -> None:
        data = experiment_decision.decide(
            [1.0, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0]
        )
        self.assertFalse(data["should_apply"])
        self.assertEqual(data["verdict"], "equal")

    def test_missing_baseline_does_not_apply(self) -> None:
        data = experiment_decision.decide([], SIGNIFICANT_BETTER_CANDIDATE)
        self.assertFalse(data["should_apply"])
        self.assertEqual(data["decision"], "do_not_apply")
        self.assertEqual(data["verdict"], "insufficient_data")
        self.assertEqual(data["risk"]["level"], "high")
        self.assertIn("baseline_missing", data["reasons"])
        self.assertIn("insufficient_data", data["risk"]["flags"])

    def test_insufficient_samples_do_not_apply(self) -> None:
        data = experiment_decision.decide([1.0], [2.0])
        self.assertFalse(data["should_apply"])
        self.assertEqual(data["verdict"], "insufficient_data")

    def test_constraint_violation_blocks_even_when_better(self) -> None:
        data = experiment_decision.decide(
            SIGNIFICANT_BETTER_BASELINE,
            SIGNIFICANT_BETTER_CANDIDATE,
            constraints=[{"metric": "耗时", "ok": False, "reason": "耗时:max"}],
        )
        self.assertFalse(data["should_apply"])
        self.assertTrue(data["risk"]["constraint_violation"])
        self.assertEqual(data["risk"]["level"], "high")
        self.assertEqual(data["constraints"]["violations"][0]["metric"], "耗时")
        self.assertTrue(
            any("constraint_violation" in reason for reason in data["reasons"])
        )

    def test_force_apply_overrides_gate_but_reports_risk(self) -> None:
        data = experiment_decision.decide(
            NOT_SIGNIFICANT_BASELINE,
            NOT_SIGNIFICANT_CANDIDATE,
            force_apply=True,
        )
        self.assertTrue(data["should_apply"])
        self.assertEqual(data["decision"], "apply_forced")
        self.assertTrue(data["force_apply"])
        self.assertIn("forced_apply", data["risk"]["flags"])

    def test_constraint_normalisation(self) -> None:
        self.assertEqual(
            experiment_decision.constraint_violations(
                [{"metric": "a", "ok": True}, {"metric": "b", "violated": True}]
            ),
            [{"metric": "b", "reason": "constraint_violation"}],
        )
        self.assertEqual(
            experiment_decision.constraint_violations(["a:min"]),
            [{"metric": None, "reason": "a:min"}],
        )
        self.assertEqual(experiment_decision.constraint_violations(None), [])

    def test_high_variance_and_small_sample_are_reported(self) -> None:
        baseline = [1.0, 20.0, 2.0, 18.0]
        candidate = [1.1, 19.0, 2.1, 18.1]
        data = experiment_decision.decide(baseline, candidate)
        self.assertIn("high_variance", data["risk"]["flags"])
        self.assertIn("few_samples", data["risk"]["flags"])
        self.assertIn(data["risk"]["level"], ("medium", "high"))

    def test_no_next_experiment_recommendation(self) -> None:
        data = experiment_decision.decide(
            NOT_SIGNIFICANT_BASELINE, NOT_SIGNIFICANT_CANDIDATE
        )
        text = json.dumps(data, ensure_ascii=False).lower()
        for token in ("next_experiment", "next experiment", "try next", "suggest"):
            self.assertNotIn(token, text)
        self.assertNotIn("recommendation", data)


if __name__ == "__main__":
    unittest.main()
