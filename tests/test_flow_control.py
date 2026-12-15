"""Cooperative pause/cancel propagation inside ``flow run``.

The daemon/job layer installs a thread-local ``RequestControl``; these tests
install the same control directly so no daemon is required.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import flow_run_store, progress_channel
from vision_cli.config import RuntimeConfig
from vision_cli.domains import flow
from vision_cli.progress_channel import RequestControl


class FlowControlTests(unittest.TestCase):
    def _run(self, spec, control=None, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(
                bin_dir=Path(tmp) / "bin",
                project_dir=Path(tmp) / "projects",
                state_dir=Path(tmp) / "state",
            )
            if control is not None:
                progress_channel.set_control_context(control)
            try:
                result = flow.flow_run(cfg, spec_json=json.dumps(spec), **kwargs)
                record = flow_run_store.read_run(cfg, result.data["run_id"])
            finally:
                progress_channel.clear_control_context()
            return result, record

    def test_pre_cancelled_control_stops_before_first_step(self) -> None:
        control = RequestControl("cancel-first")
        control.apply("cancel")
        result, record = self._run(
            {"steps": [{"id": "one", "sleep_ms": 0}, {"id": "two", "sleep_ms": 0}]},
            control=control,
        )
        self.assertEqual(result.returncode, 130)
        self.assertEqual(result.phase, "cancelled")
        self.assertTrue(result.data["cancelled"])
        self.assertEqual(result.data["cancelled_step"], "one")
        self.assertEqual(result.data["run_status"], "cancelled")
        self.assertEqual(record["status"], "cancelled")
        self.assertEqual(record["returncode"], 130)
        self.assertEqual(record["completed_steps"], [])
        self.assertTrue(result.data["results"][0]["cancelled"])
        self.assertEqual(result.data["results"][1]["reason"], "cancelled")

    def test_running_loop_is_cancelled_at_an_iteration_boundary(self) -> None:
        class _CancelDuringLoop(RequestControl):
            def __init__(self) -> None:
                super().__init__("cancel-loop")
                self.calls = 0

            def pause_point(self, *, progress=None, where: str = "") -> bool:
                self.calls += 1
                if self.calls >= 3:
                    self.apply("cancel")
                return super().pause_point(progress=progress, where=where)

        control = _CancelDuringLoop()
        started = time.monotonic()
        result, record = self._run(
            {
                "steps": [
                    {
                        "id": "loop",
                        "repeat": 100,
                        "steps": [{"id": "tick", "sleep_ms": 20}],
                    }
                ]
            },
            control=control,
        )
        elapsed = time.monotonic() - started

        self.assertEqual(result.returncode, 130)
        self.assertEqual(record["status"], "cancelled")
        self.assertLess(elapsed, 2.0)
        loop_row = result.data["results"][0]
        self.assertTrue(loop_row["cancelled"])
        self.assertEqual(loop_row["returncode"], 130)
        self.assertLess(loop_row["data"]["iterations_run"], 100)
        self.assertEqual(loop_row["data"]["stop_reason"], "cancelled")

    def test_sleep_step_interrupts_promptly(self) -> None:
        control = RequestControl("cancel-sleep")
        timer = threading.Timer(0.05, lambda: control.apply("cancel"))
        timer.start()
        started = time.monotonic()
        try:
            result, _record = self._run(
                {"steps": [{"id": "long", "sleep_ms": 5000}]}, control=control
            )
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(result.returncode, 130)
        self.assertTrue(result.data["results"][0]["cancelled"])

    def test_finally_runs_after_cancel_but_on_error_does_not(self) -> None:
        control = RequestControl("cancel-finally")
        timer = threading.Timer(0.05, lambda: control.apply("cancel"))
        timer.start()
        try:
            result, _record = self._run(
                {
                    "steps": [{"id": "long", "sleep_ms": 5000}],
                    "on_error": [{"id": "oe", "sleep_ms": 0}],
                    "finally": [{"id": "fin", "sleep_ms": 0}],
                },
                control=control,
            )
        finally:
            timer.cancel()
        self.assertEqual(result.returncode, 130)
        self.assertNotIn("on_error_results", result.data)
        self.assertEqual([row["id"] for row in result.data["finally_results"]], ["fin"])

    def test_without_control_flow_still_completes(self) -> None:
        result, record = self._run(
            {"steps": [{"id": "loop", "repeat": 2, "steps": [{"id": "tick", "sleep_ms": 1}]}]}
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(record["status"], "completed")
        self.assertFalse(result.data.get("cancelled", False))

    def test_flow_cancel_command_stops_a_running_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RuntimeConfig.load(
                bin_dir=Path(tmp) / "bin",
                project_dir=Path(tmp) / "projects",
                state_dir=Path(tmp) / "state",
            )
            box: dict[str, object] = {}

            def _run() -> None:
                box["result"] = flow.flow_run(
                    cfg,
                    spec_json=json.dumps(
                        {
                            "steps": [
                                {
                                    "id": "loop",
                                    "repeat": 100,
                                    "steps": [{"id": "tick", "sleep_ms": 50}],
                                }
                            ],
                            "finally": [{"id": "cleanup", "sleep_ms": 0}],
                        }
                    ),
                )

            runner = threading.Thread(target=_run)
            runner.start()
            run_id = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                summaries = flow_run_store.list_run_summaries(cfg)
                if summaries:
                    run_id = summaries[0]["run_id"]
                    break
                time.sleep(0.01)
            self.assertIsNotNone(run_id)
            cancelled = flow.flow_cancel(cfg, run_id)
            self.assertTrue(cancelled.data["cooperative"])
            runner.join(timeout=5.0)
            self.assertFalse(runner.is_alive())

            result = box["result"]
            record = flow_run_store.read_run(cfg, run_id)
            self.assertEqual(result.returncode, 130)
            self.assertEqual(record["status"], "cancelled")
            self.assertEqual(
                [row["id"] for row in result.data["finally_results"]], ["cleanup"]
            )

    def test_pause_blocks_at_the_next_boundary_until_resume(self) -> None:
        control = RequestControl("pause-flow")
        control.apply("pause")
        state: dict[str, object] = {}

        def _run() -> None:
            state["result"] = self._run(
                {"steps": [{"id": "one", "sleep_ms": 0}]}, control=control
            )

        runner = threading.Thread(target=_run)
        runner.start()
        time.sleep(0.15)
        self.assertTrue(runner.is_alive(), "flow should be blocked at the pause boundary")
        control.apply("resume")
        runner.join(timeout=3.0)
        self.assertFalse(runner.is_alive())
        result, record = state["result"]  # type: ignore[misc]
        self.assertEqual(result.returncode, 0)
        self.assertEqual(record["status"], "completed")


if __name__ == "__main__":
    unittest.main()
