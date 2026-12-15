"""Isolated-project tuning shell contracts (workspace/host calls mocked)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import tuning_isolated
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult
from vision_cli.errors import ConflictError, UsageError


class IsolatedTuneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "source_bin",
            project_dir=root / "source_bin" / "Project",
            state_dir=root / "state",
        )
        self.source_bin = root / "source_bin"
        self.target = root / "state" / "tune_workspaces" / "iso1"
        self.context = {
            "project": "demo",
            "component": "AI算法工具-18",
            "algo": "AI算法工具",
            "links": {},
            "roi": None,
            "baseline_params": {},
        }
        self.live_result = CommandResult(
            data={
                "algo": "AI算法工具",
                "results": [{"candidate_id": "c001", "status": "ok", "score": 1.0}],
                "valid_count": 1,
                "best": {"candidate_id": "c001", "params": {"阈值": "45"}, "score": 1.0},
                "restored": {"ok": True, "checkpoint_id": "cp1", "restored_count": 2},
                "applied_best": False,
            },
            text="live-tune ok",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patches(self, *, source_running: bool = False):
        workspace_summary = {
            "ok": True,
            "source_bin_dir": str(self.source_bin),
            "target_dir": str(self.target),
            "file_count": 3,
            "totals": {"file_count": 3},
            "categories": list(tuning_isolated.DEFAULT_CATEGORIES),
        }
        return [
            mock.patch.object(
                tuning_isolated,
                "_workspace_plan",
                return_value=(self.source_bin, self.target, {"files": []}, workspace_summary),
            ),
            mock.patch.object(
                tuning_isolated,
                "_source_host_running",
                return_value=source_running,
            ),
            mock.patch.object(
                tuning_isolated.workspace,
                "create_workspace",
                return_value={"ok": True, "copied": [], "state": "ready"},
            ),
            mock.patch.object(
                tuning_isolated.host_dom,
                "host_start",
                return_value=CommandResult(data={"started": True, "pid": 1}),
            ),
            mock.patch.object(
                tuning_isolated,
                "_wait_host_ready",
                return_value={"running": True, "webapi_online": True},
            ),
            mock.patch.object(
                tuning_isolated,
                "_stop_isolated_host",
                return_value={"ok": True, "forced": False},
            ),
            mock.patch.object(
                tuning_isolated.tuning_live,
                "algo_live_tune",
                return_value=self.live_result,
            ),
            mock.patch.object(
                tuning_isolated.tune_run_store,
                "write_run_record",
                return_value={"run_id": "run1", "run_dir": str(self.target / "run")},
            ),
            mock.patch.object(
                tuning_isolated.algo_dom,
                "_resolve_component_tune_context",
                return_value=dict(self.context),
            ),
        ]

    def _call(self, **kwargs):
        base = dict(
            project="demo",
            component="AI算法工具-18",
            space={"阈值": ["45"]},
            objective={"metric": "处理时间(us)", "goal": "minimize"},
            constraints=[{"metric": "检测结果", "eq": "通过"}],
            max_evals=1,
            frames=3,
            confirm_live=True,
        )
        base.update(kwargs)
        return tuning_isolated.algo_isolated_tune(self.cfg, **base)

    def test_plan_only_does_not_copy_or_start_host(self) -> None:
        patches = self._patches()
        with patches[0], patches[1], patches[2] as create, patches[3] as start, patches[4], patches[5], patches[6] as live, patches[7], patches[8]:
            res = self._call(confirm_live=False)
        self.assertTrue(res.data["requires_confirmation"])
        self.assertEqual(res.data["execution_mode"], "isolated_plan")
        create.assert_not_called()
        start.assert_not_called()
        live.assert_not_called()

    def test_source_host_running_is_rejected_before_workspace_copy(self) -> None:
        patches = self._patches(source_running=True)
        with patches[0], patches[1], patches[2] as create, patches[3], patches[4], patches[5], patches[6], patches[7], patches[8]:
            with self.assertRaises(ConflictError):
                self._call()
        create.assert_not_called()

    def test_apply_orchestrates_create_start_tune_stop_and_record(self) -> None:
        patches = self._patches()
        with patches[0], patches[1], patches[2] as create, patches[3] as start, patches[4], patches[5] as stop, patches[6] as live, patches[7] as record, patches[8]:
            res = self._call()
        self.assertEqual(res.data["execution_mode"], "isolated_project")
        self.assertEqual(res.data["run_id"], "run1")
        create.assert_called_once()
        start.assert_called_once()
        stop.assert_called_once()
        record.assert_called_once()
        self.assertTrue(live.call_args.kwargs["confirm_live"])
        self.assertFalse(live.call_args.kwargs["apply_best"])
        self.assertTrue(live.call_args.kwargs["no_run_record"])

    def test_apply_best_is_rejected_in_isolated_mode(self) -> None:
        with self.assertRaises(UsageError):
            self._call(apply_best=True)


if __name__ == "__main__":
    unittest.main()
