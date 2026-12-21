"""Control-plane boundaries for live and isolated tuning (host mocked)."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import progress_channel, tuning_isolated, tuning_live
from vision_cli.config import RuntimeConfig
from vision_cli.domains import runtime as rt_dom
from vision_cli.envelope import CommandResult

COMPONENT = "斑点分析工具-1"
PROJECT = "demo"


class LiveControlBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "bin",
            project_dir=root / "projects",
            state_dir=root / "state",
        )
        self.context = {
            "project": PROJECT,
            "component": COMPONENT,
            "algo": "斑点分析工具",
            "links": {},
            "roi": None,
            "baseline_params": {"二值化下限值": "80"},
        }
        self.rollback_calls: list[str] = []
        self.sample_calls: list[dict[str, object]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- host primitive mocks -------------------------------------------
    def _patchers(self, *, sample=None, pivot: threading.Event | None = None):
        def fake_get(_cfg, _keys, **_kwargs):
            return CommandResult(
                data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\Demo.xml"}}
            )

        def fake_info(_cfg, _component, **_kwargs):
            return CommandResult(data={
                "attributes": [
                    {"name": "当前斑点个数", "value": "0", "output": True},
                    {"name": "二值化下限值", "value": "80"},
                ]
            })

        def fake_checkpoint(_cfg, targets, **_kwargs):
            return CommandResult(
                data={"checkpoint_id": "cp1", "attrs": dict.fromkeys(targets, "80")}
            )

        def fake_set(_cfg, _pairs, **_kwargs):
            if pivot is not None:
                pivot.set()
            return CommandResult(data={"writes": []})

        def fake_rollback(_cfg, checkpoint_id, **_kwargs):
            self.rollback_calls.append(checkpoint_id)
            return CommandResult(
                data={"restored_count": 2, "checkpoint_id": checkpoint_id}
            )

        patchers = [
            mock.patch.object(
                tuning_live.algo_dom,
                "_resolve_component_tune_context",
                return_value=dict(self.context),
            ),
            mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=fake_get),
            mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=fake_info),
            mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=fake_checkpoint),
            mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=fake_set),
            mock.patch.object(tuning_live.rt_dom, "attr_rollback", side_effect=fake_rollback),
        ]
        if sample is not None:
            patchers.append(
                mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=sample)
            )
        return patchers

    def _fake_sample(self, _cfg, keys, **kwargs):
        self.sample_calls.append(dict(kwargs))
        frames = [
            {"index": index, "values": {key: str(index) for key in keys}}
            for index in (1, 2)
        ]
        return CommandResult(data={
            "frames_collected": len(frames),
            "summary": {"numeric": {}, "categorical": {}},
            "frames": frames,
        })

    def _call(self, *, control=None, **overrides):
        kwargs = {
            "project": PROJECT,
            "component": COMPONENT,
            "space": {"二值化下限值": ["80"]},
            "objective": {
                "metric": "当前斑点个数",
                "goal": "target",
                "target": 1,
                "tolerance": 1,
            },
            "max_evals": 1,
            "settle_ms": 0,
            "confirm_live": True,
            "no_run_record": True,
            "control": control,
        }
        kwargs.update(overrides)
        return tuning_live.algo_live_tune(self.cfg, **kwargs)

    @staticmethod
    def _run_patchers(patchers, call):
        for patcher in patchers:
            patcher.start()
        try:
            return call()
        finally:
            for patcher in reversed(patchers):
                patcher.stop()

    # ---- tests -----------------------------------------------------------
    def test_live_tune_forwards_stop_and_pause_events_to_attr_sample(self) -> None:
        control = progress_channel.RequestControl("live-forward")
        patchers = self._patchers(sample=self._fake_sample)
        result = self._run_patchers(patchers, lambda: self._call(control=control))

        self.assertEqual(result.returncode, 0)
        # One candidate sample plus the baseline comparison sample.  Both must
        # forward the same cooperative stop/pause events.
        self.assertEqual(len(self.sample_calls), 2)
        for kwargs in self.sample_calls:
            self.assertIs(kwargs["stop_event"], control.cancel_event)
            self.assertIs(kwargs["pause_event"], control.resume_event)
        self.assertEqual(result.data["baseline"]["status"], "ok")

    def test_cancel_during_sample_raises_130_and_restores_checkpoint(self) -> None:
        control = progress_channel.RequestControl("live-sample-cancel")

        def cancel_sample(_cfg, keys, **kwargs):
            self.sample_calls.append(dict(kwargs))
            control.apply("cancel")
            return CommandResult(data={
                "frames_collected": 0,
                "cancelled": True,
                "summary": {"numeric": {}, "categorical": {}},
                "frames": [],
            })

        patchers = self._patchers(sample=cancel_sample)
        with self.assertRaises(tuning_live.TuneCancelled) as caught:
            self._run_patchers(patchers, lambda: self._call(control=control))

        exc = caught.exception
        self.assertEqual(exc.returncode, 130)
        self.assertEqual(exc.phase, "cancelled")
        self.assertEqual(exc.details["checkpoint_id"], "cp1")
        self.assertEqual(self.rollback_calls, ["cp1"])
        self.assertIs(self.sample_calls[0]["stop_event"], control.cancel_event)

    def test_pause_during_sampling_blocks_between_frames_then_resumes(self) -> None:
        control = progress_channel.RequestControl("live-sample-pause")
        pivot = threading.Event()
        paused = threading.Event()
        resumed = threading.Event()
        poll_times: list[float] = []

        def sampler(_cfg, keys, **_kwargs):
            poll_times.append(time.monotonic())
            return {
                "values": {key: "1" for key in keys},
                "missing": [],
                "errors": {},
            }

        def driver() -> None:
            # attr_set happens after the candidate boundary, so pausing here
            # exercises the in-sample (frame boundary) check, not the boundary.
            if not pivot.wait(2.0):
                return
            control.apply("pause")
            paused.set()
            time.sleep(0.2)
            control.apply("resume")
            resumed.set()

        patchers = [
            *self._patchers(pivot=pivot),
            mock.patch.object(rt_dom.hc, "discover_base", return_value="BASE"),
            mock.patch.object(rt_dom.hc, "get_components", return_value=[]),
            mock.patch.object(rt_dom.hc, "get_attributes_partial", side_effect=sampler),
        ]
        thread = threading.Thread(target=driver, daemon=True)
        started = time.monotonic()
        thread.start()
        try:
            result = self._run_patchers(
                patchers,
                lambda: self._call(control=control, frames=10, interval=0.01),
            )
        finally:
            thread.join(timeout=3.0)
        elapsed = time.monotonic() - started

        self.assertTrue(paused.is_set())
        self.assertTrue(resumed.is_set())
        self.assertEqual(control.state, "running")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.data["results"][0]["frames_collected"], 10)
        gaps = [
            second - first
            for first, second in zip(poll_times, poll_times[1:])
        ]
        blocked = (gaps and max(gaps) >= 0.15) or (
            poll_times and poll_times[0] - started >= 0.15
        )
        self.assertTrue(blocked, f"sampling did not block while paused: {elapsed=} {poll_times=}")


class IsolatedCancelBoundaryTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cancel_before_live_tuning_still_stops_the_temp_host(self) -> None:
        control = progress_channel.RequestControl("iso-cancel")
        summary = {
            "ok": True,
            "source_bin_dir": str(self.source_bin),
            "target_dir": str(self.target),
            "file_count": 3,
            "categories": list(tuning_isolated.DEFAULT_CATEGORIES),
        }

        def wait_ready(*_args, **_kwargs):
            control.apply("cancel")
            return {"running": True, "webapi_online": True}

        patches = [
            mock.patch.object(
                tuning_isolated,
                "_workspace_plan",
                return_value=(self.source_bin, self.target, {"files": []}, summary),
            ),
            mock.patch.object(tuning_isolated, "_source_host_running", return_value=False),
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
            mock.patch.object(tuning_isolated, "_wait_host_ready", side_effect=wait_ready),
            mock.patch.object(
                tuning_isolated,
                "_stop_isolated_host",
                return_value={"ok": True, "forced": False},
            ),
            mock.patch.object(tuning_isolated.tuning_live, "algo_live_tune"),
            mock.patch.object(tuning_isolated.tune_run_store, "write_run_record"),
            mock.patch.object(
                tuning_isolated.algo_dom,
                "_resolve_component_tune_context",
                return_value=dict(self.context),
            ),
        ]
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5] as stop, patches[6] as live, patches[7] as record, patches[8]:
            with self.assertRaises(tuning_live.TuneCancelled) as caught:
                tuning_isolated.algo_isolated_tune(
                    self.cfg,
                    project="demo",
                    component="AI算法工具-18",
                    space={"阈值": ["45"]},
                    objective={"metric": "处理时间(us)", "goal": "minimize"},
                    max_evals=1,
                    confirm_live=True,
                    control=control,
                )

        stop.assert_called_once()
        live.assert_not_called()
        record.assert_not_called()
        exc = caught.exception
        self.assertEqual(exc.returncode, 130)
        self.assertEqual(exc.phase, "cancelled")
        self.assertTrue(exc.details["isolated"]["host_stop"]["ok"])


if __name__ == "__main__":
    unittest.main()
