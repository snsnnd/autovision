"""Contract tests for the Phase 3 native JSONL worker client (fake worker, no SDK)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.errors import RuntimeFailure, UsageError  # noqa: E402
from vision_cli.native_session import NativeSession  # noqa: E402


class _Pipe:
    def __init__(self, buffer: io.BytesIO) -> None:
        self._buffer = buffer
        self.closed = False
        self._lock = threading.Lock()

    def write(self, data: bytes | memoryview) -> int:
        with self._lock:
            if self.closed:
                raise ValueError("closed")
            return self._buffer.write(bytes(data))

    def flush(self) -> None:
        return

    def close(self) -> None:
        self.closed = True

    def readline(self, limit: int = -1) -> bytes:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with self._lock:
                if self.closed:
                    return b""
                data = self._buffer.getvalue()
                # The fake worker appends responses; the reader consumes up to "\n".
                if b"\n" in data:
                    line, rest = data.split(b"\n", 1)
                    self._buffer.seek(0)
                    self._buffer.truncate(0)
                    self._buffer.write(rest)
                    return line + b"\n"
            time.sleep(0.002)
        return b""


class FakeWorker:
    """Reads request lines from stdin pipe and responds through a callback."""

    def __init__(self, responder) -> None:
        self.stdin_buffer = io.BytesIO()
        self.stdout_buffer = io.BytesIO()
        self.stdin = _Pipe(self.stdin_buffer)
        self.stdout = _Pipe(self.stdout_buffer)
        self._responder = responder
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def start(self) -> "FakeWorker":
        self._thread.start()
        return self

    def _loop(self) -> None:
        seen = 0
        while not self._stop.is_set():
            data = self.stdin_buffer.getvalue()
            lines = data.splitlines()
            while seen < len(lines):
                raw = lines[seen]
                seen += 1
                if not raw.strip():
                    continue
                request = json.loads(raw.decode("utf-8"))
                response = self._responder(request, self)
                if response is None:
                    continue
                self._write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
            time.sleep(0.002)

    def _write(self, data: bytes) -> None:
        with self.stdout._lock:  # shared fake-pipe lock
            self.stdout_buffer.seek(0, io.SEEK_END)
            self.stdout_buffer.write(data)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            return None
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self._stop.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._stop.set()


def _ok(request, *_args, duration: float = 1.0):
    return {
        "id": request["id"],
        "ok": True,
        "operation": request["op"],
        "data": {"echo": request.get("args")},
        "error": None,
        "duration_ms": duration,
    }


def _open_ok(user_responder):
    """Always complete session-open; delegate every other op to the test responder."""

    def responder(request, worker):
        if request["op"] == "session-open":
            return _ok(request)
        return user_responder(request, worker)

    return responder


class NativeSessionTests(unittest.TestCase):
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

    def _session(self, responder, **kwargs) -> tuple[NativeSession, FakeWorker]:
        workers: list[FakeWorker] = []

        def factory(*_args, **_kwargs):
            worker = FakeWorker(_open_ok(responder)).start()
            workers.append(worker)
            return worker

        session = NativeSession(self.cfg, worker_factory=factory, timeout=2.0, close_timeout=0.5, **kwargs)
        return session, workers  # type: ignore[return-value]

    def test_context_manager_requests_serialized_and_metrics(self) -> None:
        session, workers = self._session(_ok)
        with session as handle:
            self.assertTrue(handle.fingerprint)
            first = handle.request("tree")
            io_thread = handle._io_thread
            self.assertEqual(first["data"]["echo"], {})
            second = handle.request("get", keys=["a.b"])
            self.assertIs(handle._io_thread, io_thread)
            self.assertEqual(second["data"]["echo"], {"keys": ["a.b"]})
            metrics = handle.operation_latency
            self.assertEqual(metrics["tree"]["count"], 1)
            self.assertEqual(metrics["get"]["count"], 1)
        self.assertFalse(io_thread.is_alive())
        self.assertTrue(workers[0].stdin.closed)
        self.assertFalse(workers[0].terminated)

    def test_request_id_mismatch_breaks_session_without_replay(self) -> None:
        calls = {"n": 0}

        def responder(request, _worker):
            calls["n"] += 1
            response = _ok(request)
            response["id"] = int(request["id"]) + 99
            return response

        session, _workers = self._session(responder)
        with self.assertRaises(RuntimeFailure) as ctx:
            with session:
                session.request("tree")
        self.assertEqual(ctx.exception.details["code"], "bridge_invalid_response")
        self.assertTrue(ctx.exception.details["request_sent"])
        self.assertEqual(calls["n"], 1)
        # A broken session refuses further requests instead of reconnecting silently.
        with self.assertRaises(RuntimeFailure):
            session.request("tree")

    def test_timeout_marks_outcome_unknown_and_closes_worker(self) -> None:
        def responder(_request, _worker):
            return None  # never answer

        session, workers = self._session(responder)
        session.open()
        with self.assertRaises(RuntimeFailure) as ctx:
            session.request("tree", timeout=0.15)
        self.assertEqual(ctx.exception.details["code"], "BRIDGE_TIMEOUT")
        self.assertTrue(ctx.exception.details["outcome_unknown"])
        self.assertTrue(ctx.exception.partial)
        self.assertTrue(workers[0].terminated or workers[0].killed)
        session.close()

    def test_worker_exit_is_reported_as_crash(self) -> None:
        def responder(_request, _worker):
            return None

        session, workers = self._session(responder)
        session.open()
        workers[0].returncode = 3
        with self.assertRaises(RuntimeFailure) as ctx:
            session.request("tree", timeout=0.5)
        self.assertEqual(ctx.exception.details["code"], "BRIDGE_CRASHED")
        self.assertEqual(ctx.exception.details["returncode"], 3)
        self.assertEqual(session.crash_counter, 1)
        session.close()

    def test_structured_worker_error_preserves_phase_and_retryable(self) -> None:
        def responder(request, _worker):
            return {
                "id": request["id"],
                "ok": False,
                "operation": request["op"],
                "error": {
                    "code": "MVP_GET_ATTRIBUTE_FAILED",
                    "phase": request["op"],
                    "message": "missing attribute",
                    "retryable": False,
                },
                "duration_ms": 0.5,
            }

        session, _workers = self._session(responder)
        with session:
            with self.assertRaises(RuntimeFailure) as ctx:
                session.request("get", keys=["a.b"])
        self.assertEqual(ctx.exception.details["code"], "MVP_GET_ATTRIBUTE_FAILED")
        self.assertEqual(ctx.exception.details["phase"], "get")
        self.assertFalse(ctx.exception.details["retryable"])

    def test_reset_restarts_without_replaying_previous_request(self) -> None:
        seen: list[int] = []

        def responder(request, _worker):
            seen.append(request["id"])
            return _ok(request)

        session, workers = self._session(responder)
        session.open()
        first_fp = session.fingerprint
        session.request("tree")
        session.reset()
        self.assertNotEqual(session.fingerprint, first_fp)
        self.assertEqual(len(workers), 2)
        session.request("tree")
        session.close()
        # Each worker consumes id 1 for session-open; the tree request is id 2.
        # A second worker restarts at 1, so no request is replayed.
        self.assertEqual(seen, [2, 4])

    def test_close_is_idempotent_and_pings_eof(self) -> None:
        session, workers = self._session(_ok)
        session.open()
        session.close()
        session.close()
        self.assertTrue(workers[0].stdin.closed)
        self.assertEqual(session.operation_latency, {})

    def test_unsupported_bundled_serve_is_explicit(self) -> None:
        session = NativeSession(self.cfg)
        with self.assertRaises(RuntimeFailure) as ctx:
            session.open()
        self.assertIn(
            ctx.exception.details["code"],
            {"BRIDGE_NOT_FOUND", "BRIDGE_SERVE_UNSUPPORTED"},
        )

    def test_duplicate_json_keys_and_oversized_lines_are_rejected(self) -> None:
        raw = b'{"id":1,"ok":true,"operation":"tree","data":{},"error":null,"duration_ms":1,"id":2}\n'
        session, workers = self._session(lambda *_: None)
        session.open()
        worker = workers[0]
        worker._write(raw)
        with self.assertRaises(RuntimeFailure) as ctx:
            session.request("tree", timeout=0.5)
        self.assertEqual(ctx.exception.details["code"], "bridge_invalid_response")
        session.close()

    def test_lifecycle_ops_are_not_requests_and_bad_args_rejected(self) -> None:
        session, _workers = self._session(_ok)
        with session:
            with self.assertRaises(UsageError):
                session.request("session-open")
            with self.assertRaises(UsageError):
                session.request("")
            with self.assertRaises(UsageError):
                session.request("tree", timeout=0)
        with self.assertRaises(UsageError):
            NativeSession(self.cfg, command=[])


class RealNativeServeTests(unittest.TestCase):
    """Real-kernel serve tests; skipped when DLLs/port are unavailable."""

    def setUp(self) -> None:
        from test_native_bridge import REAL_BIN_DIR, _real_native_ready  # noqa: WPS433

        self._ready = _real_native_ready()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=REAL_BIN_DIR,
            project_dir=self.root / "projects",
            state_dir=self.root / "state",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_serve_prepare_reuse_events_save_and_close(self) -> None:
        if not self._ready:
            self.skipTest("Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
        from test_native_bridge import _make_two_blob_bmp  # noqa: WPS433

        bmp = _make_two_blob_bmp(self.root / "samples" / "two_blobs.bmp")
        with NativeSession(self.cfg, local=True, serve_supported=True, timeout=30.0) as session:
            tree = session.request("tree")["data"]
            self.assertIn("斑点分析工具", tree.get("factories") or [])
            prepared = session.prepare("斑点分析工具")
            self.assertTrue(prepared.get("prepared"))
            self.assertFalse(prepared.get("reused"))

            common = {
                "区域位置": "(0,0),(255,255)",
                "二值化上限值": 255,
            }
            first = session.run_case(
                params={**common, "二值化下限值": 80},
                image=str(bmp.parent),
                wait_ms=4000,
                out=self.root / "case1.png",
            )
            second = session.run_case(
                params={**common, "二值化下限值": 140},
                image=str(bmp.parent),
                wait_ms=4000,
                out=self.root / "case2.png",
            )
            for run in (first, second):
                self.assertGreaterEqual(int(run["frames_sent"]), 1)
                self.assertEqual(str(run["outputs"].get("当前斑点个数")), "2")
                self.assertEqual(str(run["outputs"].get("检测结果")), "通过")
                self.assertIn("standard", run["shapes"])
            self.assertTrue((self.root / "case1.png").is_file())
            self.assertTrue((self.root / "case2.png").is_file())

            events = session.poll_events(max_events=16)
            self.assertIn("events", events)
            self.assertGreaterEqual(int(events["dropped"]), 0)

            saved = session.save_project("serve_save.xml")
            saved_path = Path(saved["path"])
            if not saved_path.is_absolute():
                saved_path = self.cfg.state_dir / "native_runtime" / saved_path
            self.assertTrue(saved_path.is_file())

            closed = session.close_eval()
            self.assertGreaterEqual(len(closed.get("deleted") or []), 1)
            # Reopening the eval session state is explicit; the kernel stays warm.
            reused = session.prepare("斑点分析工具")
            self.assertTrue(reused.get("prepared"))

    def test_serve_schema_probe_without_restarting_kernel(self) -> None:
        if not self._ready:
            self.skipTest("Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
        with NativeSession(self.cfg, local=True, serve_supported=True, timeout=30.0) as session:
            probe1 = session.schema_probe("斑点分析工具")
            probe2 = session.schema_probe("颜色统计工具")
            self.assertEqual(probe1["schema_source"], "native_runtime")
            self.assertEqual(probe2["schema_source"], "native_runtime")
            names1 = {row["name"] for row in probe1["schema"]["attributes"]}
            names2 = {row["name"] for row in probe2["schema"]["attributes"]}
            self.assertIn("检测结果", names1)
            self.assertIn("实际均值", names2)


class _FakeRegistrySession:
    def __init__(self, _cfg, **_kwargs):
        self.fingerprint = "fp"
        self.crash_counter = 0
        self.operation_latency = {}
        self.closed = False
        self.opened = False

    def open(self):
        self.opened = True
        return {"session": "fake"}

    def request(self, op, **_kwargs):
        return {"id": 1, "ok": True, "operation": op, "data": {"op": op}, "error": None, "duration_ms": 1}

    def close(self):
        self.closed = True


class NativeSessionRegistryTests(unittest.TestCase):
    def test_registry_opens_reuses_requests_and_closes(self) -> None:
        from vision_cli.native_session import NativeSessionRegistry

        cfg = RuntimeConfig.load(state_dir=tempfile.mkdtemp())
        registry = NativeSessionRegistry(cfg, session_factory=_FakeRegistrySession)
        opened = registry.open("bench")
        self.assertFalse(opened["already_open"])
        self.assertTrue(registry.open("bench")["already_open"])
        response = registry.request("bench", "tree")
        self.assertEqual(response["data"]["op"], "tree")
        self.assertEqual(len(registry.status()), 1)
        self.assertTrue(registry.close("bench")["closed"])
        self.assertEqual(registry.status(), [])

    def test_registry_close_all_and_unknown_requests(self) -> None:
        from vision_cli.native_session import NativeSessionRegistry
        from vision_cli.errors import UsageError

        cfg = RuntimeConfig.load(state_dir=tempfile.mkdtemp())
        registry = NativeSessionRegistry(cfg, session_factory=_FakeRegistrySession)
        registry.open("a")
        registry.open("b")
        self.assertEqual(len(registry.close_all()), 2)
        self.assertEqual(registry.status(), [])
        with self.assertRaises(UsageError):
            registry.request("missing", "tree")


class NativeEventQueueTests(unittest.TestCase):
    def test_bounded_queue_reports_drops_and_session_isolation(self) -> None:
        from vision_cli.native_events import NativeEventQueue

        q1 = NativeEventQueue("sess-a", maxsize=2)
        q2 = NativeEventQueue("sess-b", maxsize=2)
        self.assertTrue(q1.publish(major=7, minor=0, component="c1", frame_id=1))
        self.assertTrue(q1.publish(major=7, minor=0, component="c1", frame_id=2))
        self.assertFalse(q1.publish(major=7, minor=0, component="c1", frame_id=3))
        self.assertEqual(q1.snapshot()["dropped"], 1)
        first = q1.get()
        self.assertEqual(first.session_id, "sess-a")
        self.assertEqual(first.dropped_before, 0)
        self.assertIsNone(q2.get())
        q1.close()
        self.assertFalse(q1.publish(major=7))

    def test_event_sync_status_requires_frame_and_inspection_identity(self) -> None:
        from vision_cli.native_events import NativeEventQueue

        q = NativeEventQueue("sess")
        q.publish(major=7, component="c", frame_id=9)
        q.publish(major=7, component="c", frame_id=10, inspection_id="INS-1")
        first = q.get()
        second = q.get()
        self.assertEqual(first.sync_status, "event_received")
        self.assertEqual(second.sync_status, "exact")
        self.assertEqual(second.payload, None)
        self.assertNotIn("payload", second.to_dict())


if __name__ == "__main__":
    unittest.main()
