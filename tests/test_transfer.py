"""Sandbox-vs-live transfer analysis contracts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import transfer, tune_run_store
from vision_cli.errors import ValidationError


def _row(index: int, params: dict | None, score: float | None, status: str = "ok") -> dict:
    row = {
        "candidate_id": f"c{index:03d}",
        "status": status,
        "score": score,
    }
    if params is not None:
        row["params"] = params
    return row


class TransferTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name) / "state"
        self.objective = {"metric": "score", "goal": "minimize", "weight": 1}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(
        self,
        kind: str,
        rows: list[dict],
        *,
        component: str = "Tool-1",
        algo: str = "斑点分析工具",
        objective: dict | None = None,
    ) -> str:
        result = tune_run_store.write_run_record(
            state_dir=self.state,
            kind=kind,
            algo=algo,
            args={
                "component": component,
                "objective": objective or self.objective,
                "space": {"threshold": ["1", "2", "3", "4"]},
            },
            status="ok",
            metrics={"candidates": len(rows), "valid": len(rows)},
            results=rows,
        )
        return result["run_id"]

    def test_consistent_when_sandbox_and_live_scores_agree(self) -> None:
        params = [{"threshold": str(value)} for value in (1, 2, 3, 4)]
        scores = [0.1, 0.2, 0.3, 0.4]
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, params[i], scores[i]) for i in range(4)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, params[i], scores[i]) for i in range(4)],
        )
        report = transfer.analyze_transfer(self.state, sandbox, live)
        self.assertEqual(report["verdict"], "consistent")
        self.assertTrue(report["sufficient"])
        self.assertEqual(report["overlap"]["pairs"], 4)
        self.assertAlmostEqual(report["metrics"]["correlation"], 1.0, places=6)
        self.assertAlmostEqual(report["metrics"]["rank_agreement"], 1.0, places=6)
        self.assertAlmostEqual(report["metrics"]["mae"], 0.0, places=6)
        self.assertEqual(report["warnings"], [])
        json.dumps(report, allow_nan=False)

    def test_sandbox_lower_scores_overestimate_live_for_lower_better(self) -> None:
        params = [{"threshold": str(value)} for value in (1, 2, 3, 4)]
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, params[i], float(i + 1)) for i in range(4)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, params[i], float(i + 2)) for i in range(4)],
        )
        report = transfer.analyze_transfer(self.state, sandbox, live)
        self.assertEqual(report["verdict"], "overestimates_live")
        self.assertLess(report["metrics"]["mean_error"], 0)
        self.assertLess(report["metrics"]["relative_bias"], 0)
        self.assertAlmostEqual(report["metrics"]["mae"], 1.0, places=6)

    def test_sandbox_higher_scores_underestimate_live_for_lower_better(self) -> None:
        params = [{"threshold": str(value)} for value in (1, 2, 3, 4)]
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, params[i], float(i + 2)) for i in range(4)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, params[i], float(i + 1)) for i in range(4)],
        )
        report = transfer.analyze_transfer(self.state, sandbox, live)
        self.assertEqual(report["verdict"], "underestimates_live")
        self.assertGreater(report["metrics"]["mean_error"], 0)

    def test_higher_better_direction_inverts_verdict(self) -> None:
        params = [{"threshold": str(value)} for value in (1, 2, 3)]
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, params[i], float((i + 1) * 10)) for i in range(3)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, params[i], float((i + 2) * 10)) for i in range(3)],
        )
        report = transfer.analyze_transfer(
            self.state, sandbox, live, score_direction="higher_better"
        )
        # Lower sandbox scores mean the sandbox underestimates the live result.
        self.assertEqual(report["verdict"], "underestimates_live")

    def test_insufficient_data_below_min_pairs(self) -> None:
        params = [{"threshold": "1"}, {"threshold": "2"}]
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, params[i], float(i + 1)) for i in range(2)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, params[i], float(i + 1)) for i in range(2)],
        )
        report = transfer.analyze_transfer(self.state, sandbox, live, min_pairs=3)
        self.assertEqual(report["verdict"], "insufficient_data")
        self.assertFalse(report["sufficient"])
        self.assertTrue(any("min_pairs" in warning for warning in report["warnings"]))

    def test_partial_overlap_is_reported(self) -> None:
        sandbox_rows = [
            _row(0, {"threshold": "1"}, 1.0),
            _row(1, {"threshold": "2"}, 2.0),
            _row(2, {"threshold": "3"}, 3.0),
            _row(3, {"threshold": "4"}, 4.0),
        ]
        live_rows = [
            _row(0, {"threshold": "2"}, 2.0),
            _row(1, {"threshold": "3"}, 3.0),
            _row(2, {"threshold": "4"}, 4.0),
            _row(3, {"threshold": "5"}, 5.0),
        ]
        sandbox = self._write(tune_run_store.KIND_ISOLATED_TUNE, sandbox_rows)
        live = self._write(tune_run_store.KIND_LIVE_TUNE, live_rows)
        report = transfer.analyze_transfer(self.state, sandbox, live)
        self.assertEqual(report["overlap"]["pairs"], 3)
        self.assertEqual(report["overlap"]["sandbox_scored"], 4)
        self.assertEqual(report["overlap"]["live_scored"], 4)
        self.assertEqual(report["overlap"]["sandbox_ratio"], 0.75)

    def test_parameterless_candidates_fall_back_to_candidate_id(self) -> None:
        sandbox = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(0, None, 1.0), _row(1, None, 2.0), _row(2, None, 3.0)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(0, None, 1.0), _row(1, None, 2.0), _row(2, None, 3.0)],
        )
        report = transfer.analyze_transfer(self.state, sandbox, live)
        self.assertEqual(report["verdict"], "consistent")
        self.assertTrue(
            any("parameterless" in warning for warning in report["warnings"])
        )

    def test_kind_component_and_objective_mismatches_are_warnings(self) -> None:
        rows = [_row(i, {"threshold": str(i)}, float(i)) for i in range(1, 4)]
        sandbox = self._write("bench", rows, component="Tool-A")
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            rows,
            component="Tool-B",
            objective={"metric": "other", "goal": "maximize"},
        )
        report = transfer.analyze_transfer(self.state, sandbox, live)
        text = "\n".join(report["warnings"])
        self.assertIn("sandbox run kind", text)
        self.assertIn("component mismatch", text)
        self.assertIn("objective differs", text)

    def test_missing_report_is_a_validation_error(self) -> None:
        run_id = self._write(
            tune_run_store.KIND_ISOLATED_TUNE,
            [_row(i, {"threshold": str(i)}, float(i)) for i in range(3)],
        )
        live = self._write(
            tune_run_store.KIND_LIVE_TUNE,
            [_row(i, {"threshold": str(i)}, float(i)) for i in range(3)],
        )
        (self.state / "tune_runs" / run_id / "report.json").unlink()
        with self.assertRaises(ValidationError):
            transfer.analyze_transfer(self.state, run_id, live)


if __name__ == "__main__":
    unittest.main()
