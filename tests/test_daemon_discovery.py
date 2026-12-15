"""Early control registration, request discovery (recent/last_request) and Tune Lab discovery."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from vision_cli import cli, progress_channel
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import (
    VcliDaemonServer,
    last_request_path,
    write_last_request,
)
from vision_cli.domains import daemon as daemon_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import UsageError
from vision_cli.event_bus import EventBus

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "tune_lab_sse_discovery", ROOT / "tools" / "tune_lab_sse.py"
)
assert _SPEC and _SPEC.loader
tool = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = tool
_SPEC.loader.exec_module(tool)


def _make_cfg(tmp: Path) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


class _ServerHttpMixin:
    server: VcliDaemonServer

    def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        timeout: float = 5.0,
    ) -> tuple[int, dict]:
        headers = {"X-VCLI-Token": self.server.token}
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
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"error": raw}
            return exc.code, parsed


class QueuedControlTests(_ServerHttpMixin, unittest.TestCase):
    """``/v1/control`` must reach a request queued behind another RPC."""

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

    def test_pause_resume_queued_request_returns_200_not_404(self) -> None:
        first_entered = threading.Event()
        release_first = threading.Event()
        call_lock = threading.Lock()
        calls = {"count": 0}
        seen: dict[str, object] = {}

        def handler(_args):
            with call_lock:
                calls["count"] += 1
                index = calls["count"]
            control = progress_channel.get_control_context()
            if index == 1:
                first_entered.set()
                release_first.wait(10.0)
                return CommandResult(data={"which": "first"})
            seen["control"] = control
            seen["request_id"] = getattr(control, "request_id", None)
            return CommandResult(data={"which": "second"})

        args = self._fake_args(handler)

        class _Parser:
            def parse_args(self, _argv):
                return args

        results: dict[str, dict] = {}
        errors: dict[str, BaseException] = {}

        def _run(key: str, rid: str) -> None:
            try:
                results[key] = self.server.execute_cli(["demo", "block"], request_id=rid)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors[key] = exc

        with mock.patch("vision_cli.cli.build_parser", return_value=_Parser()):
            first = threading.Thread(target=_run, args=("first", "first-req"), daemon=True)
            first.start()
            self.assertTrue(first_entered.wait(10.0), "first RPC never started")

            queued = threading.Thread(target=_run, args=("queued", "queued-req"), daemon=True)
            queued.start()
            try:
                deadline = time.monotonic() + 5.0
                while (
                    time.monotonic() < deadline
                    and self.server.get_control("queued-req") is None
                ):
                    time.sleep(0.01)
                queued_control = self.server.get_control("queued-req")
                self.assertIsNotNone(queued_control, "queued RPC did not register control")

                status, body = self._request(
                    "POST", "/v1/control", {"request_id": "queued-req", "action": "pause"}
                )
                self.assertEqual(status, 200, body)
                self.assertEqual(body["state"], "paused")
                self.assertFalse(queued_control.resume_event.is_set())

                # The queued request is discoverable while the first still runs.
                _, snapshot = self._request("GET", "/v1/status")
                active_ids = {
                    str(row.get("request_id")) for row in snapshot.get("active_requests", [])
                }
                self.assertIn("queued-req", active_ids)

                status, body = self._request(
                    "POST", "/v1/control", {"request_id": "queued-req", "action": "resume"}
                )
                self.assertEqual(status, 200, body)
                self.assertEqual(body["state"], "running")
                self.assertTrue(queued_control.resume_event.is_set())
            finally:
                release_first.set()
                first.join(timeout=10.0)
                queued.join(timeout=10.0)

        self.assertFalse(first.is_alive())
        self.assertFalse(queued.is_alive())
        self.assertEqual(errors, {})
        self.assertEqual(seen["request_id"], "queued-req")
        self.assertEqual(results["queued"]["envelope"]["returncode"], 0)
        self.assertEqual(results["first"]["envelope"]["returncode"], 0)
        # Control state is dropped once the request reaches its terminal event.
        self.assertIsNone(self.server.get_control("queued-req"))
        self.assertIsNone(self.server.get_control("first-req"))

    def test_invalid_progress_file_pre_lock_failure_cleans_up(self) -> None:
        rid = "bad-progress"
        with self.assertRaises(UsageError):
            self.server.execute_cli(
                ["buffer", "projects"],
                progress_file=str(self.root / "elsewhere.jsonl"),
                request_id=rid,
            )
        self.assertIsNone(self.server.get_control(rid))
        self.assertIsNone(progress_channel.get_control_context())
        state = self.server.event_bus.status(rid)
        self.assertIsNotNone(state)
        self.assertTrue(state["finished"])
        self.assertTrue(self.server.event_bus.has_request(rid))


class RecentRequestsTests(unittest.TestCase):
    def test_recent_requests_shape_and_ttl(self) -> None:
        now = {"t": 100.0}
        bus = EventBus(ttl_s=10.0, clock=lambda: now["t"], buffer_size=4)
        rid = "recent-1"
        bus.publish(rid, "start", {})
        bus.publish(rid, "done", {"ok": True})
        bus.finish(rid, "ok")

        rows = bus.recent_requests()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        for key in ("request_id", "status", "finished", "seq", "buffered"):
            self.assertIn(key, row)
        self.assertEqual(row["request_id"], rid)
        self.assertEqual(row["status"], "ok")
        self.assertTrue(row["finished"])
        self.assertEqual(row["seq"], 2)
        self.assertEqual(row["buffered"], 2)
        # Finished requests are not "active".
        self.assertEqual(bus.active_requests(), [])

        # Past the TTL the row is swept and no longer reported.
        now["t"] += bus.ttl_s + 1.0
        self.assertEqual(bus.recent_requests(), [])
        self.assertFalse(bus.has_request(rid))

    def test_unfinished_request_is_not_recent(self) -> None:
        bus = EventBus(ttl_s=10.0)
        bus.publish("live-1", "start", {})
        self.assertEqual(bus.recent_requests(), [])

    def test_server_status_exposes_recent_requests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            server = VcliDaemonServer(cfg, port=0, write_state_file=False)
            server.start()
            try:
                rid = "status-done"
                server.event_bus.publish(rid, "start", {})
                server.event_bus.publish(rid, "done", {"ok": True})
                server.event_bus.finish(rid, "ok")

                status = server.status_snapshot()
                recent = {row["request_id"]: row for row in status["recent_requests"]}
                self.assertIn(rid, recent)
                self.assertEqual(recent[rid]["status"], "ok")
                self.assertTrue(recent[rid]["finished"])
                active = {row["request_id"] for row in status["active_requests"]}
                self.assertNotIn(rid, active)

                # The HTTP endpoint exposes the same additive fields.
                req = urllib.request.Request(
                    f"http://127.0.0.1:{server.port}/v1/status",
                    headers={"X-VCLI-Token": server.token},
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertIn(
                    rid, {row["request_id"] for row in body["recent_requests"]}
                )
            finally:
                server.shutdown()


class LastRequestTests(unittest.TestCase):
    def test_write_last_request_atomic_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            path = write_last_request(
                cfg,
                "rid_1",
                ["algo", "live-tune", "--progress"],
                started_at="2026-12-09T00:00:00+00:00",
                pid=4321,
            )
            self.assertIsNotNone(path)
            assert path is not None
            self.assertEqual(path, last_request_path(cfg))
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                data,
                {
                    "request_id": "rid_1",
                    "argv": ["algo", "live-tune", "--progress"],
                    "started_at": "2026-12-09T00:00:00+00:00",
                    "pid": 4321,
                },
            )
            # Atomic write leaves no temp file behind.
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_write_last_request_is_best_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            # A file where the daemon directory should be makes the write fail;
            # the helper must swallow the error rather than raise.
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            (cfg.state_dir / "daemon").write_text("not-a-dir", encoding="utf-8")
            self.assertIsNone(write_last_request(cfg, "rid-2", ["x"]))


class CliLastRequestTests(unittest.TestCase):
    LIVE_ARGS = [
        "algo", "live-tune",
        "--project", "demo",
        "--component", "Tool-1",
        "--space", "{}",
        "--objective", '{"metric":"x","goal":"minimize"}',
        "--progress",
    ]

    def test_progress_prints_request_id_and_writes_last_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            out = io.StringIO()
            err = io.StringIO()
            argv = ["--state-dir", str(cfg.state_dir), "--json", *self.LIVE_ARGS]
            with (
                mock.patch(
                    "vision_cli.daemon.connect_for_auto_dispatch", return_value=({}, {})
                ),
                mock.patch.object(
                    daemon_dom,
                    "daemon_exec",
                    return_value=CommandResult(data={"routed": "daemon"}),
                ),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = cli.main(argv)

            self.assertEqual(rc, 0)
            stderr = err.getvalue()
            match = re.search(r"progress request_id=([0-9a-f]{32})", stderr)
            self.assertIsNotNone(match, stderr)
            assert match is not None
            request_id = match.group(1)

            # stdout stays clean JSON (the hint is stderr-only).
            stdout = out.getvalue()
            self.assertNotIn("progress request_id", stdout)
            payload = json.loads(stdout)
            self.assertTrue(payload["ok"])

            path = last_request_path(cfg)
            self.assertTrue(path.is_file())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["request_id"], request_id)
            self.assertEqual(data["argv"], argv)
            self.assertEqual(data["pid"], os.getpid())
            self.assertIsInstance(data["started_at"], str)
            self.assertTrue(data["started_at"])


class TuneLabDiscoveryTests(unittest.TestCase):
    def test_discover_requests_merges_active_and_recent(self) -> None:
        status = {
            "event_stream": True,
            "event_stream_version": 1,
            "active_requests": [{"request_id": "active-1"}],
            "recent_requests": [{"request_id": "done-1"}, "active-1"],
        }
        discovered = tool.discover_requests(status, {"request_id": "last-1"})
        self.assertEqual(discovered["active_requests"], ["active-1"])
        self.assertEqual(discovered["recent_requests"], ["done-1", "active-1"])
        self.assertEqual(discovered["requests"], ["active-1", "done-1"])
        self.assertIsNone(discovered["suggested_request"])

        # No active request -> default to last_request when available.
        discovered = tool.discover_requests(
            {"recent_requests": [{"request_id": "done-1"}]},
            {"request_id": "last-1"},
        )
        self.assertEqual(discovered["requests"], ["done-1"])
        self.assertEqual(discovered["suggested_request"], "last-1")

        # Old daemon: fields absent, nothing to suggest.
        old = tool.discover_requests({"ok": True}, None)
        self.assertEqual(old["requests"], [])
        self.assertFalse(old["active_requests_supported"])
        self.assertFalse(old["recent_requests_supported"])
        self.assertIsNone(old["suggested_request"])

    def test_load_last_request_validates_request_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = tool.last_request_path(tmp)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "request_id": "ok-1",
                        "argv": ["algo", "live-tune"],
                        "started_at": "2026-12-09T00:00:00+00:00",
                        "pid": 12,
                    }
                ),
                encoding="utf-8",
            )
            loaded = tool.load_last_request(tmp)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["request_id"], "ok-1")

            path.write_text(json.dumps({"request_id": "../bad"}), encoding="utf-8")
            self.assertIsNone(tool.load_last_request(tmp))
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(tool.load_last_request(tmp))
            path.unlink()
            self.assertIsNone(tool.load_last_request(tmp))

    def test_list_includes_active_recent_and_last_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon_dir = root / "daemon"
            daemon_dir.mkdir(parents=True, exist_ok=True)
            (daemon_dir / "vcli_daemon.json").write_text(
                json.dumps(
                    {"pid": 1, "host": "127.0.0.1", "port": 1234, "token": "tok"}
                ),
                encoding="utf-8",
            )
            (daemon_dir / "last_request.json").write_text(
                json.dumps(
                    {
                        "request_id": "last-9",
                        "argv": ["algo", "live-tune", "--progress"],
                        "started_at": "2026-12-09T00:00:00+00:00",
                        "pid": 99,
                    }
                ),
                encoding="utf-8",
            )
            status = {
                "ok": True,
                "event_stream": True,
                "event_stream_version": 1,
                "active_requests": [],
                "recent_requests": [{"request_id": "done-9"}],
            }
            buf = io.StringIO()
            with (
                mock.patch.object(tool, "fetch_status", return_value=status),
                contextlib.redirect_stdout(buf),
            ):
                rc = tool.run_list(state_dir=root)

            self.assertEqual(rc, 0, buf.getvalue())
            report = json.loads(buf.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["active_requests"], [])
            self.assertTrue(report["active_requests_supported"])
            self.assertEqual(report["recent_requests"], ["done-9"])
            self.assertTrue(report["recent_requests_supported"])
            self.assertEqual(report["requests"], ["done-9"])
            self.assertEqual(report["last_request"]["request_id"], "last-9")
            self.assertEqual(report["suggested_request"], "last-9")


if __name__ == "__main__":
    unittest.main()
