"""Daemon event bus + SSE progress streaming tests."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from vision_cli import cli
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import VcliDaemonServer
from vision_cli.domains import daemon as daemon_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import RuntimeFailure, UsageError
from vision_cli.event_bus import EventBus, validate_request_id


def _make_cfg(tmp: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


def _prime(subscription) -> None:
    """Advance a lazy ``subscribe`` generator so it registers its queue."""
    try:
        next(subscription)
    except StopIteration:
        pass


def _next_event(subscription, timeout: float = 1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            item = next(subscription)
        except StopIteration:
            return None
        if item is not None:
            return item
    return None


def _sse_url(port: int, request_id: str, *, token: str | None = None) -> str:
    query = f"request_id={request_id}"
    if token:
        query += f"&token={token}"
    return f"http://127.0.0.1:{port}/v1/events?{query}"


def _parse_sse(text: str) -> list[dict]:
    events: list[dict] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    events.append(json.loads(payload))
    return events


class EventBusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus(buffer_size=4, ttl_s=10.0)

    def test_publish_subscribe_backlog_and_live(self) -> None:
        rid = "req-1"
        self.bus.publish(rid, "start", {"operation": "x"})
        sub = self.bus.subscribe(rid, timeout=0.05)
        try:
            first = _next_event(sub)
            self.assertEqual(first["event"], "start")
            self.bus.publish(rid, "progress", {"line": "hello"})
            live = _next_event(sub)
            self.assertEqual(live["event"], "progress")
            self.assertEqual(live["data"], {"line": "hello"})
            self.assertEqual(live["request_id"], rid)
            self.assertIsInstance(live["seq"], int)
            self.assertIn("ts", live)
        finally:
            sub.close()

    def test_late_subscriber_gets_backlog_after_finish(self) -> None:
        rid = "late"
        self.bus.publish(rid, "start", {})
        self.bus.publish(rid, "done", {"ok": True})
        self.bus.finish(rid, "ok")

        events = list(self.bus.subscribe(rid, timeout=0.05))
        self.assertEqual([e["event"] for e in events], ["start", "done"])
        self.assertEqual(self.bus.status(rid)["status"], "ok")

    def test_multiple_subscribers_all_receive(self) -> None:
        rid = "multi"
        sub1 = self.bus.subscribe(rid, timeout=0.05)
        sub2 = self.bus.subscribe(rid, timeout=0.05)
        try:
            _prime(sub1)
            _prime(sub2)
            self.bus.publish(rid, "progress", {"line": "fanout"})
            e1 = _next_event(sub1)
            e2 = _next_event(sub2)
            self.assertEqual(e1["data"], {"line": "fanout"})
            self.assertEqual(e2["data"], {"line": "fanout"})
        finally:
            sub1.close()
            sub2.close()

    def test_ring_buffer_bounds_backlog(self) -> None:
        rid = "ring"
        for index in range(7):
            self.bus.publish(rid, "progress", {"i": index})
        self.bus.finish(rid, "ok")
        events = self.bus.backlog(rid)
        self.assertEqual(len(events), 4)
        self.assertEqual([e["data"]["i"] for e in events], [3, 4, 5, 6])
        self.assertEqual([e["seq"] for e in events], [4, 5, 6, 7])

    def test_ttl_sweep_removes_finished_and_stale_requests(self) -> None:
        finished = "ttl-finished"
        self.bus.publish(finished, "start", {})
        self.bus.finish(finished, "ok")
        stale = "ttl-stale"
        self.bus.publish(stale, "progress", {})
        self.assertTrue(self.bus.has_request(finished))
        self.assertTrue(self.bus.has_request(stale))

        removed = self.bus.sweep(now=time.monotonic() + self.bus.ttl_s + 1)
        self.assertEqual(removed, 2)
        self.assertFalse(self.bus.has_request(finished))
        self.assertFalse(self.bus.has_request(stale))

    def test_finish_pushes_done_and_closes_live_subscriber(self) -> None:
        rid = "close"
        sub = self.bus.subscribe(rid, timeout=0.05)
        try:
            _prime(sub)
            self.bus.publish(rid, "progress", {"line": "a"})
            self.assertEqual(_next_event(sub)["event"], "progress")
            self.bus.publish(rid, "done", {"ok": True})
            self.bus.finish(rid, "ok")
            self.assertEqual(_next_event(sub)["event"], "done")
            self.assertIsNone(_next_event(sub, timeout=0.5))
        finally:
            sub.close()

    def test_publish_never_raises_on_bad_input(self) -> None:
        self.assertIsNone(self.bus.publish("", "progress", {}))
        # A subscriber queue failure is swallowed as well.
        sub = self.bus.subscribe("broken", timeout=0.05)
        _prime(sub)
        sub.close()
        self.bus.publish("broken", "progress", {"ok": True})

    def test_validate_request_id(self) -> None:
        self.assertEqual(validate_request_id("abc-123_X"), "abc-123_X")
        for bad in ("", "  ", "../x", "a/b", "a\\b", "a.b", "x" * 65, "\x00"):
            with self.assertRaises(UsageError):
                validate_request_id(bad)


class SseEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def _get(self, url: str, *, token: str | None = None, timeout: float = 5.0):
        headers = {}
        if token:
            headers["X-VCLI-Token"] = token
        req = urllib.request.Request(url, headers=headers)
        return urllib.request.urlopen(req, timeout=timeout)

    def test_missing_or_bad_token_is_401(self) -> None:
        self.server.event_bus.publish("req-auth", "start", {})
        for token in (None, "wrong"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get(_sse_url(self.server.port, "req-auth", token=token))
            self.assertEqual(ctx.exception.code, 401)

    def test_invalid_request_id_is_400(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get(
                f"http://127.0.0.1:{self.server.port}/v1/events",
                token=self.server.token,
            )
        self.assertEqual(ctx.exception.code, 400)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get(_sse_url(self.server.port, "..%2Fescape"), token=self.server.token)
        self.assertEqual(ctx.exception.code, 400)

    def test_unknown_request_is_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get(_sse_url(self.server.port, "never-seen"), token=self.server.token)
        self.assertEqual(ctx.exception.code, 404)

    def test_query_token_is_accepted_for_event_source(self) -> None:
        rid = "req-query-token"
        self.server.event_bus.publish(rid, "start", {})
        self.server.event_bus.publish(rid, "done", {"ok": True})
        self.server.event_bus.finish(rid, "ok")
        with self._get(_sse_url(self.server.port, rid, token=self.server.token)) as resp:
            body = resp.read().decode("utf-8")
        events = _parse_sse(body)
        self.assertEqual([e["event"] for e in events], ["start", "done"])

    def test_backlog_then_live_and_done(self) -> None:
        rid = "req-live"
        self.server.event_bus.publish(rid, "start", {"operation": "demo"})

        with self._get(_sse_url(self.server.port, rid), token=self.server.token) as resp:
            def _publish_later() -> None:
                time.sleep(0.15)
                self.server.event_bus.publish(rid, "progress", {"line": "stage one"})
                self.server.event_bus.publish(rid, "done", {"ok": True})
                self.server.event_bus.finish(rid, "ok")

            publisher = threading.Thread(target=_publish_later, daemon=True)
            publisher.start()
            events: list[dict] = []
            for raw in resp:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))
                    if events[-1].get("event") == "done":
                        break
            publisher.join(timeout=2.0)

        self.assertEqual([e["event"] for e in events], ["start", "progress", "done"])
        self.assertEqual(events[1]["data"], {"line": "stage one"})

    def test_heartbeat_is_not_printed_as_progress(self) -> None:
        rid = "req-heartbeat"
        self.server.event_heartbeat_s = 0.1
        self.server.event_bus.publish(rid, "start", {})

        base = f"http://127.0.0.1:{self.server.port}"
        buf = io.StringIO()
        reader = daemon_dom._SseProgressReader(base, self.server.token, rid, buf, read_timeout=5.0)
        self.assertTrue(reader.open())
        reader.start()
        try:
            time.sleep(0.3)  # allow several ": ping" heartbeats through
            self.server.event_bus.publish(rid, "progress", {"line": "real progress"})
            self.server.event_bus.publish(rid, "done", {"ok": True})
            self.server.event_bus.finish(rid, "ok")
            self.assertTrue(reader.wait_done(3.0))
        finally:
            reader.stop()

        text = buf.getvalue()
        self.assertIn("real progress", text)
        self.assertNotIn("ping", text)


class RpcEventBusTests(unittest.TestCase):
    LIVE_ARGV = [
        "--state-dir", None,  # substituted in setUp
        "algo", "live-tune",
        "--project", "demo",
        "--component", "Tool-1",
        "--space", '{"阈值":[1,2]}',
        "--objective", '{"metric":"x","goal":"minimize"}',
        "--confirm-live",
        "--progress",
    ]

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _argv(self) -> list[str]:
        argv = list(self.LIVE_ARGV)
        argv[1] = str(self.cfg.state_dir)
        return argv

    def _execute(self, request_id: str):
        with (
            mock.patch(
                "vision_cli.domains.algo._resolve_component_tune_context",
                return_value={
                    "project": "demo",
                    "component": "Tool-1",
                    "algo": "斑点分析工具",
                    "links": {},
                    "roi": None,
                    "baseline_params": {},
                },
            ),
            mock.patch(
                "vision_cli.tuning_live._verify_live_project",
                side_effect=RuntimeFailure("host unavailable"),
            ),
        ):
            return self.server.execute_cli(self._argv(), request_id=request_id)

    def test_rpc_publishes_start_progress_error_done(self) -> None:
        rid = "rpc-1"
        res = self._execute(rid)
        self.assertNotEqual(res["envelope"]["returncode"], 0)

        events = self.server.event_bus.backlog(rid)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[0], "start")
        self.assertIn("progress", kinds)
        self.assertIn("error", kinds)
        self.assertEqual(kinds[-1], "done")
        self.assertTrue(all(e["request_id"] == rid for e in events))
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertTrue(self.server.event_bus.status(rid)["finished"])
        self.assertEqual(self.server.event_bus.status(rid)["status"], "error")

    def test_rpc_rejects_invalid_request_id(self) -> None:
        with self.assertRaises(UsageError):
            self.server.execute_cli(["buffer", "projects"], request_id="../escape")
        with self.assertRaises(UsageError):
            self.server.execute_cli(["buffer", "projects"], request_id="x" * 100)

    def test_rpc_without_request_id_does_not_touch_bus(self) -> None:
        with (
            mock.patch(
                "vision_cli.domains.algo._resolve_component_tune_context",
                return_value={"project": "demo", "component": "Tool-1", "algo": "x", "links": {}, "roi": None, "baseline_params": {}},
            ),
            mock.patch("vision_cli.tuning_live._verify_live_project", side_effect=RuntimeFailure("nope")),
        ):
            self.server.execute_cli(self._argv())
        self.assertEqual(self.server.event_bus.request_count(), 0)


class DaemonExecSseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sse_failure_falls_back_to_progress_file(self) -> None:
        progress_file = Path(self.cfg.state_dir) / "daemon" / "progress" / "fallback.jsonl"
        captured: dict[str, object] = {}

        def fake_http(cfg, path, *, method="GET", payload=None, timeout=10.0):
            captured["payload"] = dict(payload or {})
            target = Path(payload["progress_file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("file stage one\nfile stage two\n", encoding="utf-8")
            time.sleep(0.1)
            return {
                "envelope": {"returncode": 3, "phase": "runtime", "data": {"v": 1}, "error": "boom"},
                "text": "hello",
            }

        buf = io.StringIO()
        with (
            mock.patch.object(daemon_dom, "connect_running_daemon", return_value=None),
            mock.patch.object(daemon_dom, "daemon_http_call", side_effect=fake_http),
            contextlib.redirect_stderr(buf),
        ):
            result = daemon_dom.daemon_exec(
                self.cfg,
                ["algo", "live-tune", "--progress"],
                request_id="abc123",
                progress_file=progress_file,
            )

        self.assertEqual(captured["payload"]["request_id"], "abc123")
        self.assertEqual(captured["payload"]["progress_file"], str(progress_file))
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.data, {"v": 1})
        self.assertEqual(result.text, "hello")
        self.assertIn("file stage one", buf.getvalue())
        self.assertIn("file stage two", buf.getvalue())
        self.assertFalse(progress_file.exists())

    def test_sse_end_to_end_streams_progress_and_preserves_result(self) -> None:
        server = VcliDaemonServer(self.cfg, port=0, write_state_file=True)
        server.start()
        try:
            request_id = "e2e-sse"
            progress_file = Path(self.cfg.state_dir) / "daemon" / "progress" / "e2e.jsonl"
            argv = [
                "--state-dir", str(self.cfg.state_dir),
                "algo", "live-tune",
                "--project", "demo",
                "--component", "Tool-1",
                "--space", '{"阈值":[1,2]}',
                "--objective", '{"metric":"x","goal":"minimize"}',
                "--confirm-live",
                "--progress",
            ]
            buf = io.StringIO()
            with (
                mock.patch(
                    "vision_cli.domains.algo._resolve_component_tune_context",
                    return_value={"project": "demo", "component": "Tool-1", "algo": "斑点分析工具", "links": {}, "roi": None, "baseline_params": {}},
                ),
                mock.patch(
                    "vision_cli.tuning_live._verify_live_project",
                    side_effect=RuntimeFailure("host unavailable"),
                ),
                contextlib.redirect_stderr(buf),
            ):
                result = daemon_dom.daemon_exec(
                    self.cfg,
                    argv,
                    request_id=request_id,
                    progress_file=progress_file,
                    timeout=20.0,
                )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("project check", buf.getvalue())
            self.assertFalse(progress_file.exists())
        finally:
            server.shutdown()


class CliDispatchEventTests(unittest.TestCase):
    LIVE_ARGS = [
        "algo", "live-tune",
        "--project", "demo",
        "--component", "Tool-1",
        "--space", "{}",
        "--objective", '{"metric":"x","goal":"minimize"}',
        "--progress",
    ]

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_progress_dispatch_passes_request_id_and_file(self) -> None:
        with (
            mock.patch("vision_cli.daemon.connect_for_auto_dispatch", return_value=({}, {})),
            mock.patch.object(
                daemon_dom, "daemon_exec", return_value=CommandResult(data={"routed": "daemon"})
            ) as exec_mock,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = cli.main(["--state-dir", str(self.cfg.state_dir), "--json", *self.LIVE_ARGS])

        self.assertEqual(rc, 0)
        kwargs = exec_mock.call_args.kwargs
        request_id = kwargs["request_id"]
        self.assertRegex(request_id, re.compile(r"^[0-9a-f]{32}$"))
        progress_file = Path(kwargs["progress_file"])
        self.assertEqual(progress_file.parent, Path(self.cfg.state_dir) / "daemon" / "progress")
        self.assertEqual(progress_file.name, f"{request_id}.jsonl")

    def test_explicit_local_stays_local(self) -> None:
        def fake_live_tune(cfg, **kwargs):
            kwargs["progress"]("local line")
            return CommandResult(data={"routed": "local"})

        buf = io.StringIO()
        with (
            mock.patch("vision_cli.daemon.connect_for_auto_dispatch", return_value=({}, {})),
            mock.patch.object(daemon_dom, "daemon_exec") as exec_mock,
            mock.patch("vision_cli.tuning_live.algo_live_tune", side_effect=fake_live_tune),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(buf),
        ):
            rc = cli.main(
                ["--state-dir", str(self.cfg.state_dir), "--json", "--local", *self.LIVE_ARGS]
            )

        self.assertEqual(rc, 0)
        exec_mock.assert_not_called()
        self.assertIn("local line", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
