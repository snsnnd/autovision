"""Progress callbacks for ``algo live-tune`` / ``--isolated`` (host mocked)."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import tuning_isolated, tuning_live
from vision_cli.cli import build_parser
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult

COMPONENT = "斑点分析工具-1"
PROJECT = "demo"


class LiveTuneProgressTests(unittest.TestCase):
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
        self.raise_interrupt = False

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---- mock host primitives -------------------------------------------
    def _patchers(self):
        state: dict[str, object] = {"applied": {}, "set_calls": []}
        counts = {"80": "5", "100": "2"}

        def fake_attr_get(cfg, keys, **kwargs):
            return CommandResult(
                data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\Demo.xml"}}
            )

        def fake_attr_info(cfg, comp, **kwargs):
            return CommandResult(data={
                "attributes": [
                    {"name": "当前斑点个数", "value": "0", "output": True},
                    {"name": "处理时间(us)", "value": "0", "output": True},
                    {"name": "二值化下限值", "value": "80"},
                ]
            })

        def fake_attr_checkpoint(cfg, targets, **kwargs):
            return CommandResult(
                data={"checkpoint_id": "cp1", "attrs": dict.fromkeys(targets, "80")}
            )

        def fake_attr_set(cfg, pairs, **kwargs):
            state["set_calls"].append(list(pairs))
            applied = state["applied"]
            assert isinstance(applied, dict)
            for pair in pairs:
                key, value = pair.split("=", 1)
                applied[key.split(".", 1)[1]] = value
            return CommandResult(data={"writes": []})

        def fake_attr_sample(cfg, keys, **kwargs):
            if self.raise_interrupt:
                raise KeyboardInterrupt
            applied = state["applied"]
            assert isinstance(applied, dict)
            count = counts.get(str(applied.get("二值化下限值", "80")), "0")
            frames = []
            for index in (1, 2):
                values = {}
                for key in keys:
                    short = key.split(".", 1)[1]
                    values[key] = count if short == "当前斑点个数" else "1000"
                frames.append({"index": index, "values": values})
            return CommandResult(data={
                "frames_collected": len(frames),
                "summary": {"numeric": {}, "categorical": {}},
                "frames": frames,
            })

        def fake_attr_rollback(cfg, checkpoint_id, **kwargs):
            self.rollback_calls.append(checkpoint_id)
            return CommandResult(
                data={"restored_count": 3, "checkpoint_id": checkpoint_id}
            )

        return [
            mock.patch.object(
                tuning_live.algo_dom,
                "_resolve_component_tune_context",
                return_value=dict(self.context),
            ),
            mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=fake_attr_get),
            mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=fake_attr_info),
            mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=fake_attr_checkpoint),
            mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=fake_attr_set),
            mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=fake_attr_sample),
            mock.patch.object(tuning_live.rt_dom, "attr_rollback", side_effect=fake_attr_rollback),
        ]

    def _call(self, **overrides):
        kwargs = {
            "project": PROJECT,
            "component": COMPONENT,
            "space": {"二值化下限值": ["80", "100"]},
            "objective": {"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            "max_evals": 8,
            "settle_ms": 0,
            "confirm_live": True,
            "no_run_record": True,
            "cli_argv": ["vcli", "algo", "live-tune"],
        }
        kwargs.update(overrides)
        return tuning_live.algo_live_tune(self.cfg, **kwargs)

    def test_progress_events_and_json_data_are_unchanged(self) -> None:
        patchers = self._patchers()
        lines: list[str] = []
        for patcher in patchers:
            patcher.start()
        try:
            with mock.patch.object(tuning_live.time, "monotonic", return_value=100.0):
                baseline = self._call()
                with_progress = self._call(progress=lines.append)
        finally:
            for patcher in reversed(patchers):
                patcher.stop()

        self.assertEqual(baseline.data, with_progress.data)
        self.assertEqual(baseline.returncode, with_progress.returncode)
        self.assertNotIn("progress", with_progress.data)

        text = "\n".join(lines)
        self.assertIn("project check", text)
        self.assertIn("project check ok", text)
        self.assertIn("checkpoint cp1", text)
        self.assertIn("candidate 1/2 c001", text)
        self.assertIn("candidate 2/2 c002", text)
        self.assertIn("status=ok", text)
        self.assertIn("restore baseline ok", text)

    def test_apply_best_emits_keep_line(self) -> None:
        patchers = self._patchers()
        lines: list[str] = []
        for patcher in patchers:
            patcher.start()
        try:
            with mock.patch.object(tuning_live.time, "monotonic", return_value=100.0):
                result = self._call(apply_best=True, progress=lines.append)
        finally:
            for patcher in reversed(patchers):
                patcher.stop()

        self.assertTrue(result.data["applied_best"])
        text = "\n".join(lines)
        self.assertIn("apply-best c002", text)
        self.assertNotIn("restore baseline", text)

    def test_keyboard_interrupt_is_not_swallowed_and_rolls_back(self) -> None:
        patchers = self._patchers()
        self.raise_interrupt = True
        lines: list[str] = []
        for patcher in patchers:
            patcher.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                self._call(progress=lines.append)
        finally:
            for patcher in reversed(patchers):
                patcher.stop()

        self.assertEqual(self.rollback_calls, ["cp1"])
        self.assertIn("restore baseline ok", "\n".join(lines))

    def test_progress_callback_errors_do_not_change_outcome(self) -> None:
        patchers = self._patchers()
        for patcher in patchers:
            patcher.start()
        try:
            def broken(_line: str) -> None:
                raise RuntimeError("display failed")

            with mock.patch.object(tuning_live.time, "monotonic", return_value=100.0):
                result = self._call(progress=broken)
        finally:
            for patcher in reversed(patchers):
                patcher.stop()

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.data["best"]["candidate_id"], "c002")


class IsolatedTuneProgressTests(unittest.TestCase):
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

    def _patches(self):
        workspace_summary = {
            "ok": True,
            "source_bin_dir": str(self.source_bin),
            "target_dir": str(self.target),
            "file_count": 3,
            "categories": list(tuning_isolated.DEFAULT_CATEGORIES),
        }
        return [
            mock.patch.object(
                tuning_isolated,
                "_workspace_plan",
                return_value=(self.source_bin, self.target, {"files": []}, workspace_summary),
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

    def _call(self, **overrides):
        kwargs = {
            "project": "demo",
            "component": "AI算法工具-18",
            "space": {"阈值": ["45"]},
            "objective": {"metric": "处理时间(us)", "goal": "minimize"},
            "max_evals": 1,
            "confirm_live": True,
        }
        kwargs.update(overrides)
        return tuning_isolated.algo_isolated_tune(self.cfg, **kwargs)

    def _run(self, **overrides):
        patches = self._patches()
        lines: list[str] = []
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6] as live, patches[7], patches[8]:
            result = self._call(progress=lines.append, **overrides)
        return result, lines, live

    def test_isolated_stages_are_emitted_and_forwarded_to_live_tuning(self) -> None:
        result, lines, live = self._run(discard_workspace=True)
        text = "\n".join(lines)
        self.assertEqual(result.data["run_id"], "run1")
        self.assertIn("workspace plan", text)
        self.assertIn("workspace materialize", text)
        self.assertIn("temp host start", text)
        self.assertIn("temp host ready", text)
        self.assertIn("live tuning", text)
        self.assertIn("host stop ok", text)
        self.assertIn("workspace discard ok", text)
        self.assertIn("run record run1", text)
        self.assertIsNotNone(live.call_args.kwargs["progress"])

    def test_isolated_without_discard_has_no_discard_line(self) -> None:
        _result, lines, _live = self._run(discard_workspace=False)
        self.assertNotIn("workspace discard", "\n".join(lines))


class CliProgressWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = build_parser()
        self.base = [
            "algo", "live-tune",
            "--project", "demo",
            "--component", "Tool-1",
            "--space", "{}",
            "--objective", '{"metric":"x","goal":"minimize"}',
        ]

    def _args(self, *extra: str):
        return self.parser.parse_args([*self.base, *extra])

    def test_progress_flag_writes_to_stderr_and_keeps_data(self) -> None:
        args = self._args("--progress")
        seen: dict[str, object] = {}

        def fake(cfg, **kwargs):
            seen.update(kwargs)
            kwargs["progress"]("stage-line")
            return CommandResult(data={"value": 1}, text="text")

        buf = io.StringIO()
        with mock.patch.object(tuning_live, "algo_live_tune", side_effect=fake):
            with contextlib.redirect_stderr(buf):
                result = args.handler(args)

        self.assertIn("stage-line", buf.getvalue())
        self.assertIsNotNone(seen["progress"])
        self.assertEqual(result.data, {"value": 1})

    def test_no_progress_flag_passes_none(self) -> None:
        args = self._args()
        seen: dict[str, object] = {}

        def fake(cfg, **kwargs):
            seen.update(kwargs)
            return CommandResult(data={"value": 1})

        with mock.patch.object(tuning_live, "algo_live_tune", side_effect=fake):
            args.handler(args)

        self.assertIsNone(seen["progress"])

    def test_isolated_progress_is_wired_to_stderr(self) -> None:
        args = self._args("--isolated", "--progress")
        seen: dict[str, object] = {}

        def fake(cfg, **kwargs):
            seen.update(kwargs)
            kwargs["progress"]("isolated-stage")
            return CommandResult(data={"value": 2})

        buf = io.StringIO()
        with mock.patch.object(tuning_isolated, "algo_isolated_tune", side_effect=fake):
            with contextlib.redirect_stderr(buf):
                result = args.handler(args)

        self.assertIn("isolated-stage", buf.getvalue())
        self.assertIsNotNone(seen["progress"])
        self.assertEqual(result.data, {"value": 2})

    def test_parser_exposes_progress_without_apply(self) -> None:
        node = self._subparser(("algo", "live-tune"))
        dests = {action.dest for action in node._actions}
        self.assertIn("progress", dests)
        self.assertFalse(any("--apply" in action.option_strings for action in node._actions))

    def _subparser(self, path: tuple[str, ...]):
        import argparse

        node = self.parser
        for name in path:
            action = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
            node = action.choices[name]
        return node


if __name__ == "__main__":
    unittest.main()
