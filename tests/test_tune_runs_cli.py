"""Read-only ``algo tune-runs list/show`` contracts (isolated temp state dirs)."""

from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path

from vision_cli import command_registry as registry
from vision_cli import tune_run_store
from vision_cli.commands import discovery
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError, ValidationError


def _subparser(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> argparse.ArgumentParser:
    node = parser
    for name in path:
        action = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
        node = action.choices[name]
    return node


class TuneRunsCliTests(unittest.TestCase):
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
    def _record(self, kind: str, **overrides):
        kwargs = {
            "state_dir": self.cfg.state_dir,
            "kind": kind,
            "algo": "斑点分析工具",
            "args": {"strategy": "grid", "component": "斑点分析工具-1"},
            "duration_ms": 12.5,
            "status": "ok",
            "metrics": {"candidates": 2, "valid": 1},
            "seed": 7,
            "cli_argv": ["vcli", "algo", "live-tune"],
            "results": [{"candidate_id": "c001"}, {"candidate_id": "c002"}],
        }
        kwargs.update(overrides)
        return tune_run_store.write_run_record(**kwargs)

    # ---- tests -----------------------------------------------------------
    def test_list_returns_compact_summaries_and_filters(self) -> None:
        live = self._record(
            tune_run_store.KIND_LIVE_TUNE,
            metrics={
                "candidates": 2,
                "valid": 1,
                "best_params": {"二值化下限值": "100"},
                "best_score": 0.0,
            },
        )
        bench = self._record(
            tune_run_store.KIND_BENCH,
            algo="形状匹配工具",
            metrics={"cases": 3, "ok": 2},
            results=[{"case": 1}, {"case": 2}, {"case": 3}],
        )
        isolated = self._record(
            tune_run_store.KIND_ISOLATED_TUNE,
            metrics={
                "candidates": 1,
                "valid": 1,
                "best": {"candidate_id": "c001", "params": {"阈值": "45"}, "score": 1.0},
            },
            results=[{"candidate_id": "c001"}],
        )

        result = discovery.algo_tune_runs_list(self.cfg, limit=10)
        data = result.data
        self.assertEqual(data["runs_dir"], str(self.cfg.state_dir / "tune_runs"))
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["limit"], 10)
        self.assertIsNone(data["kind"])
        by_id = {row["run_id"]: row for row in data["runs"]}
        self.assertEqual(set(by_id), {live["run_id"], bench["run_id"], isolated["run_id"]})
        for row in data["runs"]:
            self.assertTrue({
                "run_id", "kind", "created_at", "status", "algo", "duration_ms",
                "candidates", "cases", "valid", "best", "best_score",
            } <= set(row))
        self.assertEqual(by_id[live["run_id"]]["candidates"], 2)
        self.assertEqual(by_id[live["run_id"]]["best"], {"二值化下限值": "100"})
        self.assertEqual(by_id[bench["run_id"]]["candidates"], 3)
        self.assertEqual(by_id[bench["run_id"]]["cases"], 3)
        self.assertEqual(by_id[isolated["run_id"]]["best"], {"阈值": "45"})
        self.assertEqual(by_id[isolated["run_id"]]["best_score"], 1.0)

        filtered = discovery.algo_tune_runs_list(self.cfg, kind="bench")
        self.assertEqual(filtered.data["count"], 1)
        self.assertEqual(filtered.data["runs"][0]["kind"], "bench")

        limited = discovery.algo_tune_runs_list(self.cfg, limit=1)
        self.assertEqual(limited.data["count"], 1)
        self.assertEqual(len(limited.data["runs"]), 1)

        empty_dir = RuntimeConfig.load(
            bin_dir=Path(self._tmp.name) / "bin2",
            project_dir=Path(self._tmp.name) / "projects2",
            state_dir=Path(self._tmp.name) / "state2",
        )
        empty = discovery.algo_tune_runs_list(empty_dir)
        self.assertEqual(empty.data["count"], 0)
        self.assertEqual(empty.text, "(暂无 tune run 记录)")

    def test_list_is_read_only_and_validates_arguments(self) -> None:
        record = self._record(tune_run_store.KIND_AUTO_TUNE)
        run_dir = Path(record["run_dir"])
        manifest_before = (run_dir / "manifest.json").read_bytes()
        report_before = (run_dir / "report.json").read_bytes()

        discovery.algo_tune_runs_list(self.cfg, limit=5)
        discovery.algo_tune_runs_show(self.cfg, record["run_id"])
        discovery.algo_tune_runs_show(self.cfg, record["run_id"], compact=True)

        self.assertEqual((run_dir / "manifest.json").read_bytes(), manifest_before)
        self.assertEqual((run_dir / "report.json").read_bytes(), report_before)
        with self.assertRaises(UsageError):
            discovery.algo_tune_runs_list(self.cfg, limit=-1)
        with self.assertRaises(UsageError):
            discovery.algo_tune_runs_list(self.cfg, kind="nope")

    def test_show_returns_manifest_and_report_or_compact_projection(self) -> None:
        record = self._record(
            tune_run_store.KIND_LIVE_TUNE,
            metrics={"candidates": 2, "valid": 1, "best_score": 0.5},
            results=[{"candidate_id": "c001"}, {"candidate_id": "c002"}],
        )
        full = discovery.algo_tune_runs_show(self.cfg, record["run_id"])
        self.assertEqual(full.data["run_id"], record["run_id"])
        self.assertEqual(full.data["run_dir"], record["run_dir"])
        self.assertIn("manifest", full.data)
        self.assertIn("report", full.data)
        self.assertEqual(full.data["manifest"]["kind"], "live-tune")
        self.assertEqual(len(full.data["report"]["results"]), 2)

        compact = discovery.algo_tune_runs_show(
            self.cfg, record["run_id"], compact=True
        )
        self.assertNotIn("manifest", compact.data)
        self.assertNotIn("report", compact.data)
        self.assertEqual(compact.data["run_id"], record["run_id"])
        self.assertEqual(compact.data["results_count"], 2)
        self.assertEqual(compact.data["args"]["component"], "斑点分析工具-1")
        self.assertEqual(compact.data["metrics"]["candidates"], 2)
        self.assertLess(
            len(json.dumps(compact.data, ensure_ascii=False)),
            len(json.dumps(full.data, ensure_ascii=False)),
        )

    def test_show_rejects_path_traversal_missing_and_corrupt_records(self) -> None:
        for bad in ("../x", "a/b", "a\\b", "..", ".", "C:\\absolute", "", "a\x00b"):
            with self.subTest(run_id=bad), self.assertRaises(UsageError):
                discovery.algo_tune_runs_show(self.cfg, bad)
        with self.assertRaises(UsageError):
            discovery.algo_tune_runs_show(self.cfg, "does_not_exist")

        runs_dir = self.cfg.state_dir / "tune_runs"
        corrupt = runs_dir / "20260101_000000_bench_deadbeef"
        corrupt.mkdir(parents=True)
        (corrupt / "manifest.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValidationError):
            discovery.algo_tune_runs_show(self.cfg, corrupt.name)
        listed = discovery.algo_tune_runs_list(self.cfg)
        self.assertEqual(listed.data["count"], 0)
        self.assertTrue(any(row["run_id"] == corrupt.name for row in listed.data["skipped"]))

    def test_show_tolerates_missing_report(self) -> None:
        record = self._record(tune_run_store.KIND_BENCH)
        (Path(record["run_dir"]) / "report.json").unlink()
        result = discovery.algo_tune_runs_show(self.cfg, record["run_id"])
        self.assertIsNone(result.data["report"])
        self.assertEqual(result.data["manifest"]["run_id"], record["run_id"])

    def test_parser_and_registry_rows_match(self) -> None:
        from vision_cli.cli import build_parser

        parser = build_parser()
        registry.validate_parser_registry(parser)
        list_node = _subparser(parser, ("algo", "tune-runs", "list"))
        list_dests = {action.dest for action in list_node._actions}
        self.assertTrue({"limit", "kind"} <= list_dests)
        self.assertFalse(any("--apply" in action.option_strings for action in list_node._actions))
        show_node = _subparser(parser, ("algo", "tune-runs", "show"))
        show_dests = {action.dest for action in show_node._actions}
        self.assertTrue({"run_id", "compact"} <= show_dests)
        self.assertFalse(any("--apply" in action.option_strings for action in show_node._actions))

        expected = {
            "algo.tune_runs_list": (
                ("algo", "tune-runs", "list"),
                "vision_cli/commands/discovery.py:algo_tune_runs_list",
                discovery.TUNE_RUNS_LIST_SUMMARY,
            ),
            "algo.tune_runs_show": (
                ("algo", "tune-runs", "show"),
                "vision_cli/commands/discovery.py:algo_tune_runs_show",
                discovery.TUNE_RUNS_SHOW_SUMMARY,
            ),
        }
        for operation, (command, owner, summary) in expected.items():
            with self.subTest(operation=operation):
                spec = registry.get_command_spec(operation)
                self.assertEqual(spec.command, command)
                self.assertEqual(spec.owner, owner)
                self.assertEqual(spec.summary, summary)
                self.assertFalse(spec.mutating)
                self.assertEqual(spec.effect_tier, "none")
                self.assertFalse(spec.supports_apply)
                self.assertFalse(spec.supports_preview)
                self.assertFalse(spec.capability.requires_host)
                self.assertTrue(spec.capability.supports_direct)
                json.dumps(spec.to_dict(), ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
