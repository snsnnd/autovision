"""Read-only ``algo tune-runs compare/trend/report`` analytics contracts."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import command_registry as registry
from vision_cli import tune_analytics, tune_run_store
from vision_cli.cli import build_parser, main as cli_main
from vision_cli.commands import discovery
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError, ValidationError


def _subparser(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> argparse.ArgumentParser:
    node = parser
    for name in path:
        action = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
        node = action.choices[name]
    return node


class TuneAnalyticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "bin",
            project_dir=self.root / "projects",
            state_dir=self.root / "state",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- helpers ---------------------------------------------------------
    def _manual_run(
        self,
        run_id: str,
        *,
        created_at: str,
        kind: str = "live-tune",
        algo: str = "斑点分析工具",
        status: str = "ok",
        duration_ms: float | int | None = 100,
        args: dict | None = None,
        metrics: dict | None = None,
        results: list | None = None,
        write_report: bool = True,
    ) -> Path:
        run_dir = Path(self.cfg.state_dir) / tune_run_store.RUNS_DIRNAME / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        manifest = {
            "schema_version": tune_run_store.SCHEMA_VERSION,
            "run_id": run_id,
            "kind": kind,
            "created_at": created_at,
            "status": status,
            "cli_version": "test",
            "command": "vcli algo live-tune",
            "argv": ["vcli", "algo", "live-tune"],
            "args": dict(args or {}),
            "algo": algo,
            "seed": 7,
            "duration_ms": duration_ms,
            "duration": duration_ms,
            "images": [],
            "dataset": None,
            "metrics": dict(metrics or {}),
            "result": {},
            "files": {
                "manifest": "manifest.json",
                "report": "report.json",
                "command": "command.txt",
                "images": None,
            },
        }
        (run_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        if write_report:
            report = {
                "schema_version": tune_run_store.SCHEMA_VERSION,
                "run_id": run_id,
                "kind": kind,
                "created_at": created_at,
                "status": status,
                "cli_version": "test",
                "algo": algo,
                "seed": 7,
                "duration_ms": duration_ms,
                "args": dict(args or {}),
                "images": [],
                "dataset": None,
                "metrics": dict(metrics or {}),
                "results": list(results or []),
            }
            (run_dir / "report.json").write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8"
            )
        return run_dir

    def _compare_pair(self) -> tuple[str, str]:
        a_metrics = {
            "candidates": 3,
            "valid": 2,
            "best_score": 1.5,
            "best_params": {"阈值": "10"},
            "mean_candidate_ms": 50.0,
        }
        b_metrics = {
            "candidates": 4,
            "valid": 3,
            "best_score": 2.5,
            "best_params": {"阈值": "30"},
            "mean_candidate_ms": 40.0,
        }
        a = self._manual_run(
            "20260101_000000_live-tune_aaaa",
            created_at="2026-01-01T00:00:00+08:00",
            duration_ms=100,
            args={
                "space": {"阈值": [10, 20]},
                "objective": {"metric": "分数", "goal": "maximize"},
            },
            metrics=a_metrics,
            results=[{"candidate_id": "c1", "status": "ok"}],
        )
        b = self._manual_run(
            "20260102_000000_live-tune_bbbb",
            created_at="2026-01-02T00:00:00+08:00",
            duration_ms=150,
            args={
                "space": {"阈值": [10, 30], "下限": 5},
                "objective": {"metric": "分数", "goal": "maximize"},
            },
            metrics=b_metrics,
            results=[{"candidate_id": "c1", "status": "ok"}],
        )
        return a.name, b.name

    # ---- compare ---------------------------------------------------------
    def test_compare_same_and_different_runs(self) -> None:
        run_a, run_b = self._compare_pair()

        data = tune_analytics.compare_runs(self.cfg, run_a, run_b)
        self.assertFalse(data["same_run"])
        self.assertTrue(data["comparable"])
        self.assertEqual(data["run_a"]["run_id"], run_a)
        self.assertEqual(data["run_b"]["run_id"], run_b)
        self.assertEqual(data["best_score_delta"], 1.0)
        self.assertEqual(data["candidate_count_delta"], 1)
        self.assertEqual(data["valid_delta"], 1)
        self.assertEqual(data["duration_ms_delta"], 50)
        self.assertEqual(
            data["changed_params"]["阈值"], {"a": [10, 20], "b": [10, 30]}
        )
        self.assertEqual(data["params"]["added"], {"下限": 5})
        self.assertNotIn("kind", data["changed_fields"])
        self.assertNotIn("algo", data["changed_fields"])
        self.assertIn("created_at", data["changed_fields"])
        self.assertIn("duration_ms", data["changed_fields"])
        self.assertFalse(data["objective"]["changed"])
        self.assertEqual(data["metric_deltas"]["mean_candidate_ms"]["delta"], -10.0)
        self.assertEqual(data["metric_deltas"]["candidates"]["delta"], 1)
        self.assertEqual(data["metric_deltas"]["valid"]["delta"], 1)
        self.assertEqual(data["metrics"]["a"]["mean_candidate_ms"], 50.0)
        self.assertEqual(
            data["best"]["params_changed"]["阈值"], {"a": "10", "b": "30"}
        )
        json.dumps(data, ensure_ascii=False)

        same = tune_analytics.compare_runs(self.cfg, run_a, run_a)
        self.assertTrue(same["same_run"])
        self.assertEqual(same["changed_fields"], [])
        self.assertEqual(same["changed_params"], {})
        self.assertEqual(same["best_score_delta"], 0.0)
        self.assertEqual(same["candidate_count_delta"], 0)
        self.assertEqual(same["duration_ms_delta"], 0)
        self.assertEqual(same["metric_deltas"]["mean_candidate_ms"]["delta"], 0.0)

        text = discovery.algo_tune_runs_compare(self.cfg, run_a, run_b).text
        self.assertIn(f"{run_a} -> {run_b}", text)
        self.assertIn("best_score", text)

    def test_compare_tolerates_missing_fields_and_requires_report(self) -> None:
        run_a, _ = self._compare_pair()
        empty = self._manual_run(
            "20260103_000000_live-tune_cccc",
            created_at="2026-01-03T00:00:00+08:00",
            args={},
            metrics={},
            results=[],
        )
        data = tune_analytics.compare_runs(self.cfg, run_a, empty.name)
        self.assertIsNone(data["best_score_delta"])
        self.assertIsNone(data["valid"]["delta"])
        self.assertTrue(data["objective"]["changed"])
        self.assertEqual(data["params"]["b"], {})
        self.assertEqual(data["params"]["removed"], {"阈值": [10, 20]})

        no_report = self._manual_run(
            "20260104_000000_live-tune_dddd",
            created_at="2026-01-04T00:00:00+08:00",
            metrics={"candidates": 1, "valid": 1, "best_score": 9.0},
            write_report=False,
        )
        with self.assertRaises(ValidationError):
            tune_analytics.compare_runs(self.cfg, run_a, no_report.name)

    # ---- trend -----------------------------------------------------------
    def _trend_runs(self) -> list[str]:
        specs = (
            ("20260101_000000_live-tune_a1", "2026-01-01T00:00:00+08:00", "live-tune", "算法A", 100, {"candidates": 2, "valid": 1, "best_score": 1.0}),
            ("20260102_000000_auto-tune_a2", "2026-01-02T00:00:00+08:00", "auto-tune", "算法A", 120, {"candidates": 3, "valid": 2, "best_score": 1.5}),
            ("20260103_000000_live-tune_b3", "2026-01-03T00:00:00+08:00", "live-tune", "算法B", 90, {"candidates": 1, "valid": 1, "best_score": 2.0}),
            ("20260104_000000_live-tune_a4", "2026-01-04T00:00:00+08:00", "live-tune", "算法A", 80, {"candidates": 4, "valid": 3, "best_score": 2.5}),
        )
        ids: list[str] = []
        for run_id, created_at, kind, algo, duration, metrics in specs:
            self._manual_run(
                run_id,
                created_at=created_at,
                kind=kind,
                algo=algo,
                duration_ms=duration,
                metrics=metrics,
                results=[{"candidate_id": "c1", "status": "ok"}],
            )
            ids.append(run_id)
        return ids

    def test_trend_order_filters_limit_and_deltas(self) -> None:
        ids = self._trend_runs()

        data = tune_analytics.trend_runs(self.cfg)
        self.assertEqual([row["run_id"] for row in data["runs"]], ids)
        self.assertEqual(data["count"], 4)
        first = data["runs"][0]
        self.assertEqual(first["best_score"], 1.0)
        self.assertEqual(
            first["deltas"],
            {"best_score": None, "duration_ms": None, "valid": None, "candidates": None},
        )
        second = data["runs"][1]
        self.assertEqual(second["deltas"]["best_score"], 0.5)
        self.assertEqual(second["deltas"]["duration_ms"], 20)
        self.assertEqual(second["deltas"]["valid"], 1)
        self.assertEqual(second["deltas"]["candidates"], 1)
        fourth = data["runs"][3]
        self.assertEqual(fourth["deltas"]["best_score"], 0.5)
        self.assertEqual(fourth["deltas"]["duration_ms"], -10)
        self.assertIn("best_params", fourth)

        filtered = tune_analytics.trend_runs(self.cfg, algo="算法A")
        self.assertEqual(
            [row["run_id"] for row in filtered["runs"]],
            [ids[0], ids[1], ids[3]],
        )
        self.assertEqual(filtered["runs"][1]["deltas"]["best_score"], 0.5)
        self.assertEqual(filtered["runs"][2]["deltas"]["best_score"], 1.0)
        self.assertEqual(filtered["algo"], "算法A")

        live = tune_analytics.trend_runs(self.cfg, kind="live-tune")
        self.assertEqual(
            [row["run_id"] for row in live["runs"]], [ids[0], ids[2], ids[3]]
        )
        self.assertEqual(live["kind"], "live-tune")

        limited = tune_analytics.trend_runs(self.cfg, limit=2)
        self.assertEqual([row["run_id"] for row in limited["runs"]], [ids[2], ids[3]])
        self.assertEqual(limited["count"], 2)
        self.assertIsNone(limited["runs"][0]["deltas"]["best_score"])
        self.assertEqual(limited["runs"][1]["deltas"]["best_score"], 0.5)
        self.assertEqual(limited["runs"][1]["deltas"]["duration_ms"], -10)

        empty = tune_analytics.trend_runs(self.cfg, limit=0)
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["runs"], [])

        self.assertIn(ids[3], discovery.algo_tune_runs_trend(self.cfg).text)
        with self.assertRaises(UsageError):
            tune_analytics.trend_runs(self.cfg, limit=-1)
        with self.assertRaises(UsageError):
            tune_analytics.trend_runs(self.cfg, kind="nope")

    def test_trend_skips_corrupt_records(self) -> None:
        ids = self._trend_runs()
        base = Path(self.cfg.state_dir) / tune_run_store.RUNS_DIRNAME
        corrupt_manifest = base / "20260105_000000_bench_bad"
        corrupt_manifest.mkdir(parents=True)
        (corrupt_manifest / "manifest.json").write_text("{not json", encoding="utf-8")
        corrupt_report = base / "20260106_000000_live-tune_bad"
        corrupt_report.mkdir(parents=True)
        (corrupt_report / "manifest.json").write_text(
            json.dumps(
                {
                    "run_id": corrupt_report.name,
                    "created_at": "2026-01-06T00:00:00+08:00",
                    "kind": "live-tune",
                    "algo": "算法A",
                    "metrics": {},
                }
            ),
            encoding="utf-8",
        )
        (corrupt_report / "report.json").write_text("{oops", encoding="utf-8")
        missing_report = base / "20260107_000000_live-tune_noRep"
        missing_report.mkdir(parents=True)
        (missing_report / "manifest.json").write_text(
            json.dumps(
                {
                    "run_id": missing_report.name,
                    "created_at": "2026-01-07T00:00:00+08:00",
                    "kind": "live-tune",
                    "algo": "算法A",
                    "metrics": {},
                }
            ),
            encoding="utf-8",
        )

        data = tune_analytics.trend_runs(self.cfg)
        self.assertEqual([row["run_id"] for row in data["runs"]], ids)
        skipped_ids = {row["run_id"] for row in data["skipped"]}
        self.assertIn(corrupt_manifest.name, skipped_ids)
        self.assertIn(corrupt_report.name, skipped_ids)
        self.assertIn(missing_report.name, skipped_ids)

    # ---- report ----------------------------------------------------------
    def _report_run(self) -> str:
        run_dir = self._manual_run(
            "20260105_000000_auto-tune_rep1",
            created_at="2026-01-05T00:00:00+08:00",
            kind="auto-tune",
            duration_ms=123.4,
            args={
                "space": {"阈值": [10, 20]},
                "objective": {"metric": "分数", "goal": "maximize"},
            },
            metrics={
                "candidates": 2,
                "valid": 2,
                "best_score": 1.0,
                "best_params": {"阈值": "10"},
                "mean_candidate_ms": 12.5,
            },
            results=[
                {"candidate_id": "c1", "status": "ok", "score": 0.5, "duration_ms": 10},
                {"candidate_id": "c2", "status": "ok", "score": 1.0, "duration_ms": 15},
            ],
        )
        return run_dir.name

    def test_report_markdown_json_and_atomic_out(self) -> None:
        run_id = self._report_run()

        data = tune_analytics.build_report(self.cfg, run_id)
        self.assertEqual(data["run_id"], run_id)
        self.assertEqual(data["summary"]["best_score"], 1.0)
        self.assertEqual(data["results"], {"count": 2, "status_counts": {"ok": 2}})
        self.assertEqual(data["params"], {"阈值": [10, 20]})
        self.assertEqual(data["objective"]["metric"], "分数")
        json.dumps(data, ensure_ascii=False)
        markdown = data["markdown"]
        for heading in ("## Parameters", "## Objective", "## Metrics", "## Results", "## Artifacts"):
            self.assertIn(heading, markdown)
        self.assertIn(run_id, markdown)
        self.assertIn("斑点分析工具", markdown)
        self.assertIn("分数", markdown)
        self.assertIn("c2", markdown)

        default = discovery.algo_tune_runs_report(self.cfg, run_id)
        self.assertEqual(default.text, markdown)
        self.assertNotIn("out", default.data)

        out_dir = self.root / "reports"
        out_dir.mkdir()
        out = out_dir / "run.md"
        out.write_text("OLD", encoding="utf-8")
        written = discovery.algo_tune_runs_report(self.cfg, run_id, out=str(out))
        self.assertEqual(out.read_text(encoding="utf-8"), markdown)
        self.assertEqual(written.data["out"], str(out.resolve()))
        self.assertIn("报告已写入", written.text)
        self.assertEqual(list(out_dir.glob("*.tmp")), [])

        # A failed replace must keep the previous file intact and clean the temp.
        out.write_text("OLD2", encoding="utf-8")
        with mock.patch(
            "vision_cli.tune_analytics.os.replace", side_effect=OSError("boom")
        ):
            with self.assertRaises(OSError):
                tune_analytics.write_report_file(self.cfg, out, "NEW CONTENT")
        self.assertEqual(out.read_text(encoding="utf-8"), "OLD2")
        self.assertEqual(list(out_dir.glob("*.tmp")), [])

        # CLI: --json emits only the envelope; default prints Markdown text.
        env_buf = io.StringIO()
        with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
            with contextlib.redirect_stdout(env_buf):
                rc = cli_main([
                    "--state-dir", str(self.cfg.state_dir),
                    "--local", "--json",
                    "algo", "tune-runs", "report", run_id,
                ])
        self.assertEqual(rc, 0)
        envelope = json.loads(env_buf.getvalue())
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["operation"], "algo.tune_runs_report")
        self.assertEqual(envelope["data"]["markdown"], markdown)

        text_buf = io.StringIO()
        with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
            with contextlib.redirect_stdout(text_buf):
                rc = cli_main([
                    "--state-dir", str(self.cfg.state_dir),
                    "--local",
                    "algo", "tune-runs", "report", run_id,
                ])
        self.assertEqual(rc, 0)
        self.assertTrue(text_buf.getvalue().lstrip().startswith("# Tune Run Report:"))
        self.assertIn("## Metrics", text_buf.getvalue())

    def test_report_conclusion_uses_observations_and_baseline_run(self) -> None:
        baseline_obs = [10.0, 10.2, 9.8, 10.1, 9.9, 10.0]
        candidate_obs = [5.0, 5.2, 4.8, 5.1, 4.9, 5.0]
        baseline_run = self._manual_run(
            "20260106_000000_live-tune_base1",
            created_at="2026-01-06T00:00:00+08:00",
            metrics={
                "candidates": 1,
                "valid": 1,
                "best_score": 10.0,
                "candidate_observations": baseline_obs,
            },
        )
        run_id = self._manual_run(
            "20260107_000000_live-tune_cand1",
            created_at="2026-01-07T00:00:00+08:00",
            metrics={
                "candidates": 1,
                "valid": 1,
                "best_score": 5.0,
                "candidate_observations": candidate_obs,
            },
        ).name

        data = tune_analytics.build_report(
            self.cfg, run_id, baseline_run_id=baseline_run.name
        )
        conclusion = data["conclusion"]
        self.assertEqual(conclusion["verdict"], "better_significant")
        self.assertTrue(conclusion["significant"])
        self.assertTrue(conclusion["should_apply"])
        self.assertEqual(conclusion["deploy_recommendation"], "deploy_recommended")
        self.assertGreater(conclusion["confidence"], 0.9)
        self.assertEqual(conclusion["risk"]["level"], "low")
        self.assertEqual(conclusion["n"], {"baseline": 6, "candidate": 6})
        self.assertEqual(data["baseline_run_id"], baseline_run.name)
        json.dumps(data, ensure_ascii=False, allow_nan=False)

        markdown = data["markdown"]
        self.assertIn("## Conclusion", markdown)
        self.assertIn("better_significant", markdown)
        self.assertIn("deploy_recommended", markdown)
        # Explicitly: no next-experiment advice in the report.
        lowered = markdown.lower()
        for token in ("next_experiment", "next experiment", "try next", "suggest"):
            self.assertNotIn(token, lowered)

    def test_report_conclusion_infers_baseline_and_handles_missing(self) -> None:
        run_id = self._manual_run(
            "20260108_000000_live-tune_infer1",
            created_at="2026-01-08T00:00:00+08:00",
            metrics={
                "candidates": 1,
                "valid": 1,
                "best_score": 5.0,
                "baseline_score": 10.0,
                "baseline_observations": [10.0, 10.2, 9.8, 10.1],
                "candidate_observations": [5.0, 5.2, 4.8, 5.1],
            },
        ).name
        inferred = tune_analytics.build_report(self.cfg, run_id)["conclusion"]
        self.assertEqual(inferred["verdict"], "better_significant")
        self.assertTrue(inferred["significant"])

        missing = self._manual_run(
            "20260109_000000_live-tune_nobase",
            created_at="2026-01-09T00:00:00+08:00",
            metrics={"candidates": 1, "valid": 1, "best_score": 5.0},
        ).name
        conclusion = tune_analytics.build_report(self.cfg, missing)["conclusion"]
        self.assertEqual(conclusion["verdict"], "insufficient_data")
        self.assertFalse(conclusion["should_apply"])
        self.assertEqual(
            conclusion["deploy_recommendation"], "insufficient_evidence"
        )

    # ---- safety ----------------------------------------------------------
    def test_traversal_missing_corrupt_and_read_only(self) -> None:
        run_a, run_b = self._compare_pair()
        run_a_dir = Path(self.cfg.state_dir) / tune_run_store.RUNS_DIRNAME / run_a
        manifest_before = (run_a_dir / "manifest.json").read_bytes()
        report_before = (run_a_dir / "report.json").read_bytes()

        for bad in ("../x", "a/b", "a\\b", "..", ".", "C:\\absolute", "", "a\x00b"):
            with self.subTest(run_id=bad):
                with self.assertRaises(UsageError):
                    tune_analytics.build_report(self.cfg, bad)
                with self.assertRaises(UsageError):
                    tune_analytics.compare_runs(self.cfg, bad, run_b)
                with self.assertRaises(UsageError):
                    tune_analytics.compare_runs(self.cfg, run_a, bad)

        with self.assertRaises(UsageError):
            tune_analytics.build_report(self.cfg, "does_not_exist")
        with self.assertRaises(UsageError):
            tune_analytics.compare_runs(self.cfg, run_a, "does_not_exist")

        # Missing report: structured error for compare/report, skipped by trend.
        no_report_dir = self._manual_run(
            "20260106_000000_live-tune_noRep",
            created_at="2026-01-06T00:00:00+08:00",
            metrics={"best_score": 3.0},
            write_report=False,
        )
        with self.assertRaises(ValidationError):
            tune_analytics.build_report(self.cfg, no_report_dir.name)
        with self.assertRaises(ValidationError):
            tune_analytics.compare_runs(self.cfg, run_a, no_report_dir.name)

        # Corrupt manifest / report: structured errors, never partial writes.
        corrupt_manifest = Path(self.cfg.state_dir) / tune_run_store.RUNS_DIRNAME / "20260107_000000_bench_corrupt"
        corrupt_manifest.mkdir(parents=True)
        (corrupt_manifest / "manifest.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValidationError):
            tune_analytics.compare_runs(self.cfg, run_a, corrupt_manifest.name)
        with self.assertRaises(ValidationError):
            tune_analytics.build_report(self.cfg, corrupt_manifest.name)

        corrupt_report = self._manual_run(
            "20260108_000000_live-tune_badRep",
            created_at="2026-01-08T00:00:00+08:00",
            metrics={"candidates": 1},
        )
        (corrupt_report / "report.json").write_text("{oops", encoding="utf-8")
        with self.assertRaises(ValidationError):
            tune_analytics.compare_runs(self.cfg, run_a, corrupt_report.name)
        with self.assertRaises(ValidationError):
            tune_analytics.build_report(self.cfg, corrupt_report.name)
        skipped = {
            row["run_id"] for row in tune_analytics.trend_runs(self.cfg)["skipped"]
        }
        self.assertIn(corrupt_manifest.name, skipped)
        self.assertIn(corrupt_report.name, skipped)
        self.assertIn(no_report_dir.name, skipped)

        # Analytics never modifies existing records.
        tune_analytics.compare_runs(self.cfg, run_a, run_b)
        tune_analytics.trend_runs(self.cfg)
        tune_analytics.build_report(self.cfg, run_a)
        self.assertEqual((run_a_dir / "manifest.json").read_bytes(), manifest_before)
        self.assertEqual((run_a_dir / "report.json").read_bytes(), report_before)

        # --out must never write inside the immutable run store.
        with self.assertRaises(UsageError):
            tune_analytics.write_report_file(self.cfg, run_a_dir / "extra.md", "x")
        self.assertFalse((run_a_dir / "extra.md").exists())

    # ---- parser / registry ----------------------------------------------
    def test_parser_and_registry_exactness(self) -> None:
        parser = build_parser()
        registry.validate_parser_registry(parser)

        compare = _subparser(parser, ("algo", "tune-runs", "compare"))
        self.assertEqual(compare.get_default("op"), "algo.tune_runs_compare")
        self.assertTrue({"run_a", "run_b"} <= {a.dest for a in compare._actions})
        trend = _subparser(parser, ("algo", "tune-runs", "trend"))
        self.assertEqual(trend.get_default("op"), "algo.tune_runs_trend")
        self.assertTrue({"algo", "kind", "limit"} <= {a.dest for a in trend._actions})
        kind_action = next(a for a in trend._actions if a.dest == "kind")
        self.assertEqual(tuple(kind_action.choices), discovery.TUNE_RUN_KINDS)
        report = _subparser(parser, ("algo", "tune-runs", "report"))
        self.assertEqual(report.get_default("op"), "algo.tune_runs_report")
        self.assertTrue({"run_id", "out", "baseline_run"} <= {a.dest for a in report._actions})
        self.assertIsNone(report.get_default("baseline_run"))
        for node in (compare, trend, report):
            self.assertFalse(
                any("--apply" in action.option_strings for action in node._actions)
            )

        expected = {
            "algo.tune_runs_compare": (
                ("algo", "tune-runs", "compare"),
                "vision_cli/commands/discovery.py:algo_tune_runs_compare",
                discovery.TUNE_RUNS_COMPARE_SUMMARY,
            ),
            "algo.tune_runs_trend": (
                ("algo", "tune-runs", "trend"),
                "vision_cli/commands/discovery.py:algo_tune_runs_trend",
                discovery.TUNE_RUNS_TREND_SUMMARY,
            ),
            "algo.tune_runs_report": (
                ("algo", "tune-runs", "report"),
                "vision_cli/commands/discovery.py:algo_tune_runs_report",
                discovery.TUNE_RUNS_REPORT_SUMMARY,
            ),
        }
        for operation, (command, owner, summary) in expected.items():
            with self.subTest(operation=operation):
                spec = registry.get_command_spec(operation)
                self.assertEqual(spec.command, command)
                self.assertEqual(spec.owner, owner)
                self.assertEqual(spec.summary, summary)
                # ``report --out`` writes an artifact, so its registry effect
                # is conservatively ``artifact``; compare/trend stay read-only.
                if operation == "algo.tune_runs_report":
                    self.assertTrue(spec.mutating)
                    self.assertEqual(spec.effect_tier, "applied_to_disk")
                    self.assertEqual(spec.side_effects, ("write_artifacts",))
                else:
                    self.assertFalse(spec.mutating)
                    self.assertEqual(spec.effect_tier, "none")
                self.assertFalse(spec.supports_apply)
                self.assertFalse(spec.supports_preview)
                self.assertFalse(spec.capability.requires_host)
                self.assertFalse(spec.capability.requires_native)
                self.assertTrue(spec.capability.supports_direct)
                self.assertTrue(spec.capability.supports_daemon)
                json.dumps(spec.to_dict(), ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
