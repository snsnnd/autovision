"""Daemon control plane (pause/resume/cancel), tuning checkpoints and SSE caps."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from vision_cli import progress_channel, tuning_isolated, tuning_live
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import VcliDaemonServer
from vision_cli.domains import daemon as daemon_dom
from vision_cli.envelope import CommandResult


def _make_cfg(tmp: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


def _parse_sse(text: str) -> list[dict]:
    events: list[dict] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    events.append(json.loads(payload))
    return events


class _ServerHttpMixin:
    server: VcliDaemonServer

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        token: str | None | bool = True,
    ) -> tuple[int, dict]:
        headers: dict[str, str] = {}
        if token is True:
            headers["X-VCLI-Token"] = self.server.token
        elif isinstance(token, str):
            headers["X-VCLI-Token"] = token
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"error": raw}
            return exc.code, parsed


class ControlEndpointTests(_ServerHttpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def test_invalid_action_and_request_id_are_400(self) -> None:
        status, body = self._request(
            "POST", "/v1/control", {"request_id": "ok-id", "action": "warp"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])

        status, _body = self._request(
            "POST", "/v1/control", {"request_id": "../escape", "action": "pause"}
        )
        self.assertEqual(status, 400)

        status, _body = self._request("POST", "/v1/control", {"action": "pause"})
        self.assertEqual(status, 400)

    def test_unknown_request_is_404(self) -> None:
        status, body = self._request(
            "POST", "/v1/control", {"request_id": "never-seen", "action": "pause"}
        )
        self.assertEqual(status, 404)
        self.assertFalse(body["ok"])

    def test_control_requires_token(self) -> None:
        status, _body = self._request(
            "POST",
            "/v1/control",
            {"request_id": "tok", "action": "pause"},
            token=False,
        )
        self.assertEqual(status, 401)

    def test_pause_resume_cancel_publish_state_events(self) -> None:
        rid = "ctl-sse"
        control = self.server.register_control(rid)

        status, body = self._request(
            "POST", "/v1/control", {"request_id": rid, "action": "pause"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "paused")
        self.assertFalse(control.resume_event.is_set())

        status, body = self._request(
            "POST", "/v1/control", {"request_id": rid, "action": "resume"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "running")
        self.assertTrue(control.resume_event.is_set())

        status, body = self._request(
            "POST", "/v1/control", {"request_id": rid, "action": "cancel"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "cancelling")
        self.assertTrue(control.is_cancelled())

        control.finish()
        self.server.event_bus.publish(rid, "done", {"ok": False, "returncode": 130})
        self.server.event_bus.finish(rid, "error")

        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}/v1/events?request_id={rid}",
            headers={"X-VCLI-Token": self.server.token},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            events = _parse_sse(resp.read().decode("utf-8"))

        states = [e["data"]["state"] for e in events if e["event"] == "state"]
        self.assertEqual(states, ["running", "paused", "resumed", "cancelling", "cancelled"])
        self.assertEqual(events[-1]["event"], "done")

    def test_pause_and_resume_are_idempotent(self) -> None:
        rid = "ctl-idem"
        control = self.server.register_control(rid)
        try:
            _, first = self._request(
                "POST", "/v1/control", {"request_id": rid, "action": "pause"}
            )
            _, second = self._request(
                "POST", "/v1/control", {"request_id": rid, "action": "pause"}
            )
            self.assertTrue(first["changed"])
            self.assertFalse(second["changed"])
            self.assertEqual(second["state"], "paused")

            _, third = self._request(
                "POST", "/v1/control", {"request_id": rid, "action": "resume"}
            )
            _, fourth = self._request(
                "POST", "/v1/control", {"request_id": rid, "action": "resume"}
            )
            self.assertTrue(third["changed"])
            self.assertFalse(fourth["changed"])
            self.assertEqual(fourth["state"], "running")
        finally:
            self.server.drop_control(rid)

    def test_finished_request_is_409(self) -> None:
        rid = "ctl-done"
        self.server.event_bus.publish(rid, "start", {})
        self.server.event_bus.publish(rid, "done", {"ok": True})
        self.server.event_bus.finish(rid, "ok")
        status, body = self._request(
            "POST", "/v1/control", {"request_id": rid, "action": "pause"}
        )
        self.assertEqual(status, 409)
        self.assertFalse(body["ok"])

    def test_terminal_control_state_is_409(self) -> None:
        rid = "ctl-terminal"
        control = self.server.register_control(rid)
        try:
            self._request("POST", "/v1/control", {"request_id": rid, "action": "cancel"})
            control.finish()
            status, body = self._request(
                "POST", "/v1/control", {"request_id": rid, "action": "pause"}
            )
            self.assertEqual(status, 409)
            self.assertTrue(body.get("terminal"))
        finally:
            self.server.drop_control(rid)


class RpcControlRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def _fake_args(self, handler) -> object:
        class _Args:
            pass

        args = _Args()
        args.op = "demo.block"
        args.bin_dir = str(self.cfg.bin_dir)
        args.project_dir = str(self.cfg.project_dir)
        args.state_dir = str(self.cfg.state_dir)
        args.handler = handler
        args.local = False
        args.via_daemon = False
        args.progress = False
        return args

    def _run_with_handler(self, rid: str, handler):
        args = self._fake_args(handler)

        class _Parser:
            def parse_args(self, _argv):
                return args

        box: dict[str, object] = {}

        def _run() -> None:
            try:
                box["res"] = self.server.execute_cli(["demo", "block"], request_id=rid)
            except BaseException as exc:  # noqa: BLE001 - propagated for asserts
                box["exc"] = exc

        patcher = mock.patch("vision_cli.cli.build_parser", return_value=_Parser())
        patcher.start()
        thread = threading.Thread(target=_run)
        thread.start()
        return box, thread, patcher

    def test_rpc_registers_control_and_honours_pause_resume_cancel(self) -> None:
        rid = "rpc-control"
        started = threading.Event()
        seen: dict[str, object] = {}

        def handler(_args):
            control = progress_channel.get_control_context()
            seen["control"] = control
            started.set()
            while True:
                if control.pause_point(where="unit"):
                    raise tuning_live.TuneCancelled("cancelled by test")
                time.sleep(0.01)

        box, thread, patcher = self._run_with_handler(rid, handler)
        try:
            self.assertTrue(started.wait(10.0))
            control = seen["control"]
            self.assertIsNotNone(control)

            status, body = self._post(rid, "pause")
            self.assertEqual(status, 200)
            self.assertEqual(body["state"], "paused")
            self.assertFalse(control.resume_event.is_set())

            status, body = self._post(rid, "resume")
            self.assertEqual(status, 200)
            self.assertEqual(body["state"], "running")
            self.assertTrue(control.resume_event.is_set())

            status, body = self._post(rid, "cancel")
            self.assertEqual(status, 200)
            self.assertEqual(body["state"], "cancelling")

            thread.join(timeout=5.0)
        finally:
            if thread.is_alive():
                # Never leak a non-daemon handler thread on an early failure.
                self.server.apply_control(rid, "cancel")
                thread.join(timeout=5.0)
            patcher.stop()
            self.server.drop_control(rid)

        self.assertFalse(thread.is_alive())
        res = box["res"]
        self.assertEqual(res["envelope"]["returncode"], 130)  # type: ignore[index]
        self.assertEqual(res["envelope"]["phase"], "cancelled")  # type: ignore[index]
        self.assertIsNone(self.server.get_control(rid))
        self.assertIsNone(progress_channel.get_control_context())

        events = self.server.event_bus.backlog(rid)
        states = [e["data"]["state"] for e in events if e["event"] == "state"]
        for expected in ("running", "paused", "resumed", "cancelling", "cancelled"):
            self.assertIn(expected, states)
        self.assertEqual(events[-1]["event"], "done")

    def test_rpc_without_request_id_creates_no_control(self) -> None:
        started = threading.Event()

        def handler(_args):
            started.set()
            return CommandResult(data={"ok": True})

        args = self._fake_args(handler)

        class _Parser:
            def parse_args(self, _argv):
                return args

        with mock.patch("vision_cli.cli.build_parser", return_value=_Parser()):
            self.server.execute_cli(["demo", "block"])
        self.assertTrue(started.is_set())
        self.assertEqual(self.server._controls, {})
        self.assertEqual(self.server.event_bus.request_count(), 0)

    def _post(self, rid: str, action: str) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}/v1/control",
            data=json.dumps({"request_id": rid, "action": action}).encode("utf-8"),
            headers={
                "X-VCLI-Token": self.server.token,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, json.loads(raw) if raw else {}


class LiveTuneControlTests(unittest.TestCase):
    """Pause/cancel at candidate boundaries with mocked host primitives."""

    COMPONENT = "斑点分析工具-1"
    PROJECT = "demo"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "bin",
            project_dir=root / "projects",
            state_dir=root / "state",
        )
        self.context = {
            "project": self.PROJECT,
            "component": self.COMPONENT,
            "algo": "斑点分析工具",
            "links": {},
            "roi": None,
            "baseline_params": {"二值化下限值": "80"},
        }
        self.rollback_calls: list[str] = []
        self.control: progress_channel.RequestControl | None = None
        self.sample_calls = 0
        self.received_stop_event: object = "unset"
        self.paused_seen = threading.Event()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_sample(self, _cfg, keys, **kwargs):
        self.sample_calls += 1
        self.received_stop_event = kwargs.get("stop_event", "absent")
        if self.sample_calls == 1 and self.control is not None:
            mode = getattr(self, "_first_sample_action", None)
            if mode == "pause":
                self.control.apply("pause")

                def _resume() -> None:
                    # Resume only after the boundary actually observed the
                    # pause, so the test is deterministic under load.
                    self.paused_seen.wait(5.0)
                    self.control.apply("resume")  # type: ignore[union-attr]

                threading.Thread(target=_resume, daemon=True).start()
            elif mode == "cancel":
                self.control.apply("cancel")
        count = "5"
        frames = []
        for index in (1, 2):
            values = {}
            for key in keys:
                values[key] = count
            frames.append({"index": index, "values": values})
        return CommandResult(
            data={
                "frames_collected": len(frames),
                "summary": {"numeric": {}, "categorical": {}},
                "frames": frames,
            }
        )

    def _patches(self):
        def fake_get(_cfg, _keys, **_kwargs):
            return CommandResult(
                data={"values": {tuning_live.PROJECT_ATTR: r"D:\work\Demo.xml"}}
            )

        def fake_info(_cfg, _component, **_kwargs):
            return CommandResult(
                data={
                    "attributes": [
                        {"name": "当前斑点个数", "value": "0", "output": True},
                        {"name": "处理时间(us)", "value": "0", "output": True},
                        {"name": "二值化下限值", "value": "80"},
                    ]
                }
            )

        def fake_checkpoint(_cfg, targets, **_kwargs):
            return CommandResult(data={"checkpoint_id": "cp1", "attrs": dict.fromkeys(targets, "80")})

        def fake_set(_cfg, _pairs, **_kwargs):
            return CommandResult(data={"writes": []})

        def fake_rollback(_cfg, checkpoint_id, **_kwargs):
            self.rollback_calls.append(checkpoint_id)
            return CommandResult(data={"restored_count": 2, "checkpoint_id": checkpoint_id})

        return [
            mock.patch.object(
                tuning_live.algo_dom,
                "_resolve_component_tune_context",
                return_value=dict(self.context),
            ),
            mock.patch.object(tuning_live.rt_dom, "attr_get", side_effect=fake_get),
            mock.patch.object(tuning_live.rt_dom, "attr_info", side_effect=fake_info),
            mock.patch.object(tuning_live.rt_dom, "attr_checkpoint", side_effect=fake_checkpoint),
            mock.patch.object(tuning_live.rt_dom, "attr_set", side_effect=fake_set),
            mock.patch.object(tuning_live.rt_dom, "attr_sample", side_effect=self._fake_sample),
            mock.patch.object(tuning_live.rt_dom, "attr_rollback", side_effect=fake_rollback),
        ]

    def _run(self, *, control, action: str, **overrides):
        self.control = control
        self._first_sample_action = action
        lines: list[str] = []

        def _progress(line: str) -> None:
            lines.append(line)
            if "paused at candidate" in line:
                self.paused_seen.set()

        patchers = self._patches()
        for patcher in patchers:
            patcher.start()
        try:
            result = tuning_live.algo_live_tune(
                self.cfg,
                project=self.PROJECT,
                component=self.COMPONENT,
                space={"二值化下限值": ["80", "100"]},
                objective={"metric": "当前斑点个数", "goal": "minimize"},
                max_evals=8,
                settle_ms=0,
                confirm_live=True,
                no_run_record=True,
                progress=_progress,
                control=control,
                **overrides,
            )
        finally:
            for patcher in reversed(patchers):
                patcher.stop()
        return result, lines

    def test_pause_blocks_at_candidate_boundary_then_resumes(self) -> None:
        control = progress_channel.RequestControl("live-pause")
        result, lines = self._run(control=control, action="pause")

        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.data["results"]), 2)
        # Two candidate windows plus the post-search baseline re-sample used by
        # the significance/apply decision.
        self.assertEqual(self.sample_calls, 3)
        self.assertEqual(self.rollback_calls, ["cp1"])
        text = "\n".join(lines)
        self.assertIn("paused at candidate 2/2", text)
        self.assertIn("restore baseline ok", text)
        self.assertEqual(control.state, "running")
        # The cancel event was forwarded to attr_sample when supported.
        self.assertIs(self.received_stop_event, control.cancel_event)

    def test_cancel_at_candidate_boundary_raises_130_and_restores(self) -> None:
        control = progress_channel.RequestControl("live-cancel")
        with self.assertRaises(tuning_live.TuneCancelled) as ctx:
            self._run(control=control, action="cancel")

        exc = ctx.exception
        self.assertEqual(exc.returncode, 130)
        self.assertEqual(exc.phase, "cancelled")
        self.assertEqual(exc.details["cancelled_at"], "candidate 2/2")
        self.assertEqual(exc.details["checkpoint_id"], "cp1")
        self.assertEqual(self.rollback_calls, ["cp1"])
        # Only the first candidate ran; the second was cancelled beforehand.
        self.assertEqual(self.sample_calls, 1)
        self.assertEqual(control.state, "cancelling")


class IsolatedCancelTests(unittest.TestCase):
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
        self.live_result = CommandResult(data={"results": [{"status": "ok"}]}, text="ok")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patches(self, *, wait_ready=None, live_side_effect=None):
        summary = {
            "ok": True,
            "source_bin_dir": str(self.source_bin),
            "target_dir": str(self.target),
            "file_count": 3,
            "categories": list(tuning_isolated.DEFAULT_CATEGORIES),
        }
        ready = wait_ready or (lambda *_a, **_k: {"running": True, "webapi_online": True})
        live_patch = (
            mock.patch.object(tuning_isolated.tuning_live, "algo_live_tune", side_effect=live_side_effect)
            if live_side_effect is not None
            else mock.patch.object(
                tuning_isolated.tuning_live, "algo_live_tune", return_value=self.live_result
            )
        )
        return [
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
            mock.patch.object(tuning_isolated, "_wait_host_ready", side_effect=ready),
            mock.patch.object(
                tuning_isolated,
                "_stop_isolated_host",
                return_value={"ok": True, "forced": False},
            ),
            live_patch,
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

    def _call(self, control):
        return tuning_isolated.algo_isolated_tune(
            self.cfg,
            project="demo",
            component="AI算法工具-18",
            space={"阈值": ["45"]},
            objective={"metric": "处理时间(us)", "goal": "minimize"},
            max_evals=1,
            confirm_live=True,
            control=control,
        )

    def test_cancel_before_live_tuning_stops_host_and_skips_record(self) -> None:
        control = progress_channel.RequestControl("iso-stage")

        def wait_ready(*_args, **_kwargs):
            control.apply("cancel")
            return {"running": True, "webapi_online": True}

        patches = self._patches(wait_ready=wait_ready)
        # start/create/ready/stop/live/record/context
        with patches[0], patches[1], patches[2], patches[3], patches[4] as ready, patches[5] as stop, patches[6] as live, patches[7] as record, patches[8]:
            with self.assertRaises(tuning_live.TuneCancelled) as ctx:
                self._call(control)

        ready.assert_called_once()
        stop.assert_called_once()
        live.assert_not_called()
        record.assert_not_called()
        exc = ctx.exception
        self.assertEqual(exc.returncode, 130)
        self.assertEqual(exc.phase, "cancelled")
        self.assertEqual(exc.details["isolated"]["host_stop"]["ok"], True)

    def test_cancel_inside_live_tuning_still_stops_host(self) -> None:
        control = progress_channel.RequestControl("iso-inner")
        patches = self._patches(
            live_side_effect=tuning_live.TuneCancelled("inner", details={"inner": True})
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5] as stop, patches[6], patches[7] as record, patches[8]:
            with self.assertRaises(tuning_live.TuneCancelled) as ctx:
                self._call(control)

        stop.assert_called_once()
        record.assert_not_called()
        self.assertTrue(ctx.exception.details.get("inner"))
        self.assertIn("host_stop", ctx.exception.details["isolated"])


class ClientCapabilityTests(unittest.TestCase):
    def test_daemon_supports_event_stream(self) -> None:
        self.assertTrue(
            daemon_dom._daemon_supports_event_stream(
                {"event_stream": True, "event_stream_version": 1}
            )
        )
        for old in (
            None,
            {},
            {"event_stream": True},
            {"event_stream": False, "event_stream_version": 1},
            {"event_stream": True, "event_stream_version": 0},
            {"event_stream": True, "event_stream_version": "x"},
        ):
            self.assertFalse(daemon_dom._daemon_supports_event_stream(old))

    def test_old_daemon_skips_sse_and_uses_progress_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            progress_file = progress_channel.progress_dir(cfg.state_dir) / "old.jsonl"
            meta = {"host": "127.0.0.1", "port": 9, "token": "t", "pid": 1}
            old_status = {"ok": True}  # no event_stream capability

            def fake_http(_cfg, _path, *, payload=None, **_kwargs):
                target = Path(payload["progress_file"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("file stage one\nfile stage two\n", encoding="utf-8")
                time.sleep(0.1)
                return {
                    "envelope": {"returncode": 0, "phase": "ok", "data": {"v": 1}},
                    "text": "",
                }

            buf = io.StringIO()
            with (
                mock.patch.object(
                    daemon_dom, "connect_running_daemon", return_value=(meta, old_status)
                ),
                mock.patch.object(daemon_dom, "_SseProgressReader") as reader_cls,
                mock.patch.object(daemon_dom, "daemon_http_call", side_effect=fake_http),
                contextlib.redirect_stderr(buf),
            ):
                result = daemon_dom.daemon_exec(
                    cfg,
                    ["algo", "live-tune", "--progress"],
                    request_id="old-request",
                    progress_file=progress_file,
                    timeout=10.0,
                )

            reader_cls.assert_not_called()
            self.assertEqual(result.returncode, 0)
            self.assertIn("file stage one", buf.getvalue())
            self.assertIn("file stage two", buf.getvalue())
            self.assertFalse(progress_file.exists())


if __name__ == "__main__":
    unittest.main()
