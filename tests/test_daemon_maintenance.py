"""Daemon maintenance, capability advertisement, resync and stop-cleanup tests."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from vision_cli import progress_channel
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import (
    VcliDaemonServer,
    daemon_lock_path,
    daemon_state_path,
)
from vision_cli.event_bus import EventBus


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


class EventBusResyncTests(unittest.TestCase):
    def test_backlog_after_filters_by_seq(self) -> None:
        bus = EventBus(buffer_size=16, ttl_s=10.0)
        rid = "resync"
        for index in range(5):
            bus.publish(rid, "progress", {"i": index})
        bus.finish(rid, "ok")

        self.assertEqual([e["seq"] for e in bus.backlog_after(rid, 0)], [1, 2, 3, 4, 5])
        self.assertEqual([e["seq"] for e in bus.backlog_after(rid, 3)], [4, 5])
        self.assertEqual(bus.backlog_after(rid, 5), [])
        self.assertEqual(bus.backlog_after("missing", 1), [])

    def test_subscribe_after_seq_replays_only_missing(self) -> None:
        bus = EventBus(buffer_size=16, ttl_s=10.0)
        rid = "sub-after"
        bus.publish(rid, "start", {})
        bus.publish(rid, "progress", {"line": "a"})
        bus.publish(rid, "done", {"ok": True})
        bus.finish(rid, "ok")

        events = list(bus.subscribe(rid, timeout=0.05, after_seq=1))
        self.assertEqual([e["seq"] for e in events], [2, 3])
        self.assertEqual([e["event"] for e in events], ["progress", "done"])


class StatusCapabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def _get_json(self, path: str) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}{path}",
            headers={"X-VCLI-Token": self.server.token},
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_status_advertises_event_stream_and_active_requests(self) -> None:
        status = self._get_json("/v1/status")
        self.assertTrue(status["event_stream"])
        self.assertEqual(status["event_stream_version"], 1)
        self.assertIsInstance(status["active_requests"], list)

    def test_active_requests_include_inflight_control_state(self) -> None:
        rid = "active-1"
        self.server.register_control(rid)
        try:
            status = self._get_json("/v1/status")
            rows = {row["request_id"]: row for row in status["active_requests"]}
            self.assertIn(rid, rows)
            self.assertEqual(rows[rid]["control_state"], "running")
            self.assertEqual(rows[rid]["status"], "running")
            self.assertIn("subscribers", rows[rid])
        finally:
            self.server.drop_control(rid)


class AfterSeqReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def _events_url(self, rid: str, after: str | None) -> str:
        query = f"request_id={rid}"
        if after is not None:
            query += f"&after_seq={after}"
        return f"http://127.0.0.1:{self.server.port}/v1/events?{query}"

    def _get(self, url: str):
        req = urllib.request.Request(url, headers={"X-VCLI-Token": self.server.token})
        return urllib.request.urlopen(req, timeout=5.0)

    def _seed(self, rid: str) -> None:
        self.server.event_bus.publish(rid, "start", {})
        self.server.event_bus.publish(rid, "progress", {"line": "one"})
        self.server.event_bus.publish(rid, "done", {"ok": True})
        self.server.event_bus.finish(rid, "ok")

    def test_after_seq_replays_only_newer_events(self) -> None:
        rid = "replay-1"
        self._seed(rid)
        with self._get(self._events_url(rid, "1")) as resp:
            events = _parse_sse(resp.read().decode("utf-8"))
        self.assertEqual([e["seq"] for e in events], [2, 3])
        self.assertEqual([e["event"] for e in events], ["progress", "done"])

    def test_missing_after_seq_replays_full_backlog(self) -> None:
        rid = "replay-2"
        self._seed(rid)
        with self._get(self._events_url(rid, None)) as resp:
            events = _parse_sse(resp.read().decode("utf-8"))
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])

    def test_invalid_after_seq_is_400(self) -> None:
        rid = "replay-3"
        self._seed(rid)
        for raw in ("abc", "-1", "1.5"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get(self._events_url(rid, raw))
            self.assertEqual(ctx.exception.code, 400)

    def test_after_seq_still_404_for_unknown_request(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get(self._events_url("never-seen", "3"))
        self.assertEqual(ctx.exception.code, 404)


class MaintenanceSweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def _write_progress(self, name: str, *, age_s: float) -> Path:
        path = progress_channel.progress_dir(self.cfg.state_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("line\n", encoding="utf-8")
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
        return path

    def test_run_maintenance_sweeps_events_and_progress_files(self) -> None:
        rid = "maint-1"
        self.server.event_bus.publish(rid, "start", {})
        self.server.event_bus.finish(rid, "ok")
        stale = self._write_progress("stale.jsonl", age_s=3600)
        fresh = self._write_progress("fresh.jsonl", age_s=0)
        self.server.progress_ttl_s = 60.0

        result = self.server.run_maintenance(
            now=time.monotonic() + self.server.event_bus.ttl_s + 5,
            file_now=time.time(),
        )

        self.assertGreaterEqual(result["events_removed"], 1)
        self.assertEqual(result["progress_removed"], 1)
        self.assertFalse(self.server.event_bus.has_request(rid))
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_inflight_request_progress_file_is_kept(self) -> None:
        rid = "maint-active"
        self.server.event_bus.publish(rid, "start", {})
        subscription = self.server.event_bus.subscribe(rid, timeout=0.05)
        next(subscription)  # prime: register the subscriber so the request survives
        try:
            path = self._write_progress(f"{rid}.jsonl", age_s=3600)
            self.server.progress_ttl_s = 60.0
            result = self.server.run_maintenance(
                now=time.monotonic() + self.server.event_bus.ttl_s + 5,
                file_now=time.time(),
            )
            self.assertTrue(path.exists())
            self.assertEqual(result["progress_removed"], 0)
        finally:
            subscription.close()

    def test_run_maintenance_never_raises_for_missing_dir(self) -> None:
        self.assertEqual(
            progress_channel.sweep_progress_files(self.root / "absent", ttl_s=1),
            0,
        )
        result = self.server.run_maintenance()
        self.assertEqual(result["progress_removed"], 0)


class MaintenanceLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.maintenance_interval_s = 0.02
        self.server.event_bus.ttl_s = 0.05
        self.server.progress_ttl_s = 0.05
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()

    def test_short_interval_thread_sweeps_and_stops(self) -> None:
        rid = "lifecycle-1"
        self.server.event_bus.publish(rid, "start", {})
        self.server.event_bus.finish(rid, "ok")
        path = progress_channel.progress_dir(self.cfg.state_dir) / "old.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
        stamp = time.time() - 60
        os.utime(path, (stamp, stamp))

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not self.server.event_bus.has_request(rid) and not path.exists():
                break
            time.sleep(0.02)

        self.assertFalse(self.server.event_bus.has_request(rid))
        self.assertFalse(path.exists())
        self.assertIsNotNone(self.server._maintenance_thread)
        self.assertTrue(self.server._maintenance_thread.is_alive())

        self.server.shutdown()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self.server._maintenance_thread.is_alive():
            time.sleep(0.01)
        self.assertFalse(self.server._maintenance_thread.is_alive())
        self.assertTrue(self.server._shutdown_done.is_set())


class ShutdownCleanupRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_concurrent_shutdown_removes_metadata_and_lock_once(self) -> None:
        server = VcliDaemonServer(self.cfg, port=0, write_state_file=True)
        server.start()
        state_file = daemon_state_path(self.cfg)
        lock_file = daemon_lock_path(self.cfg)
        self.assertTrue(state_file.is_file())
        self.assertTrue(lock_file.is_file())

        errors: list[BaseException] = []

        def _stop() -> None:
            try:
                server.shutdown()
            except BaseException as exc:  # noqa: BLE001 - report thread failures
                errors.append(exc)

        threads = [threading.Thread(target=_stop) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertTrue(server._shutdown_done.is_set())
        self.assertIsNone(server._httpd)
        self.assertIsNone(server._lock_path)
        self.assertFalse(state_file.exists())
        self.assertFalse(lock_file.exists())
        # Idempotent: a later call returns immediately.
        started = time.monotonic()
        server.shutdown()
        self.assertLess(time.monotonic() - started, 1.0)

    def test_wait_until_stopped_returns_only_after_cleanup(self) -> None:
        server = VcliDaemonServer(self.cfg, port=0, write_state_file=True)
        server.start()
        state_file = daemon_state_path(self.cfg)

        def _stop() -> None:
            time.sleep(0.1)
            server.shutdown()

        stopper = threading.Thread(target=_stop)
        stopper.start()
        started = time.monotonic()
        server.wait_until_stopped()
        self.assertLess(time.monotonic() - started, 5.0)
        # Mimic daemon_run: the foreground caller also runs shutdown and must
        # not return before the stop handler finished cleanup.
        server.shutdown()
        stopper.join(timeout=5.0)
        self.assertTrue(server._shutdown_done.is_set())
        self.assertFalse(state_file.exists())


if __name__ == "__main__":
    unittest.main()
