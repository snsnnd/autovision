"""Local, hardware-free resilience tests for the Hub Runner.

These tests drive `vision_cli.hub_runner` against a tiny in-process HTTP stub that
implements only the `/api/v1/runner/*` protocol. No real Hub server, git binary or
Python project is started; step processes are short local `python -c` commands.
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vision_cli import hub_runner as hr
from vision_cli.config import RuntimeConfig
from vision_cli.errors import RuntimeFailure
from vision_cli.hub_client import HubClient, RunnerSettings

_ATTEMPT_ID = "attempt-0001"
_JOB_ID = "job-0001"
_RUNNER_TOKEN = "runner-token"
_FENCING = 7
_COMMIT_OID = "0" * 40


def _make_cfg(root: Path) -> RuntimeConfig:
    base = root / "cfg"
    bin_dir = base / "bin"
    com_dll = bin_dir / "Com_dll"
    proj_dir = base / "projects"
    state_dir = base / "state"
    com_dll.mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _StubState:
    """Mutable behaviour/counters for the runner-protocol stub."""

    def __init__(self, pipeline: dict, source_files: dict[str, bytes]) -> None:
        self.pipeline = pipeline
        self.source = _tar_bytes(source_files)
        self.lock = threading.Lock()

        self.claim_remaining = 1
        self.claim_calls = 0
        self.source_calls = 0
        self.start_calls = 0
        self.heartbeat_calls = 0
        self.log_calls: list[dict] = []
        # Count every result attempt, and only accepted (non-rejected) payloads.
        self.result_calls: list[dict] = []
        self.accepted_results: list[dict] = []
        self.artifact_calls: list[str] = []
        self.accepted_artifacts: list[dict] = []

        # Configurable failure injection: (http_status, hub_error_code)
        self.start_status: tuple[int, str] | None = None
        self.logs_status: tuple[int, str] | None = None
        self.result_status: tuple[int, str] | None = None
        self.heartbeat_status: tuple[int, str] | None = None
        self.artifact_status: tuple[int, str] | None = None
        self.artifact_fail_after: int | None = None
        self.heartbeat_cancel = False


def _start_stub(pipeline: dict, source_files: dict[str, bytes] | None = None):
    state = _StubState(pipeline, source_files or {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # pragma: no cover
            return

        def _json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _err(self, status: int, hub_code: str) -> None:
            self._json(
                status,
                {"error": {"code": hub_code, "message": "stub rejection", "request_id": "stub-req", "details": {}}},
            )

        def _empty(self, status: int = 204) -> None:
            self.send_response(status)
            self.end_headers()

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def _auth(self) -> bool:
            if self.headers.get("Authorization") == f"Bearer {_RUNNER_TOKEN}":
                return True
            self._err(401, "UNAUTHENTICATED")
            return False

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != f"/api/v1/runner/attempts/{_ATTEMPT_ID}/source":
                self._err(404, "NOT_FOUND")
                return
            if not self._auth():
                return
            with state.lock:
                state.source_calls += 1
            self.send_response(200)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Length", str(len(state.source)))
            self.end_headers()
            self.wfile.write(state.source)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._body()
            if path == "/api/v1/runner/claim":
                if not self._auth():
                    return
                with state.lock:
                    state.claim_calls += 1
                    if state.claim_remaining <= 0:
                        self._empty(204)
                        return
                    state.claim_remaining -= 1
                self._json(
                    200,
                    {
                        "id": _JOB_ID,
                        "repository_id": "repo-0001",
                        "commit_oid": _COMMIT_OID,
                        "pipeline_path": ".hub/pipeline.json",
                        "attempt_detail": {"id": _ATTEMPT_ID, "fencing_token": _FENCING},
                        "pipeline_json": json.dumps(state.pipeline, ensure_ascii=False),
                    },
                )
                return

            prefix = f"/api/v1/runner/attempts/{_ATTEMPT_ID}/"
            if not path.startswith(prefix):
                self._err(404, "NOT_FOUND")
                return
            action = path[len(prefix):]
            if not self._auth():
                return
            if int(self.headers.get("X-Fencing-Token", "0") or "0") != _FENCING:
                self._err(409, "STALE_ATTEMPT")
                return

            if action == "start":
                with state.lock:
                    state.start_calls += 1
                    status = state.start_status
                if status is not None:
                    self._err(*status)
                else:
                    self._empty(204)
                return

            if action == "heartbeat":
                with state.lock:
                    state.heartbeat_calls += 1
                    status = state.heartbeat_status
                    cancel = state.heartbeat_cancel
                if status is not None:
                    self._err(*status)
                else:
                    self._json(200, {"cancel_requested": bool(cancel)})
                return

            if action == "logs":
                with state.lock:
                    status = state.logs_status
                    if status is None:
                        state.log_calls.append(json.loads(body.decode("utf-8")))
                if status is not None:
                    self._err(*status)
                else:
                    self._empty(204)
                return

            if action == "artifacts":
                name = self.headers.get("X-Artifact-Name", "artifact.bin")
                with state.lock:
                    state.artifact_calls.append(name)
                    status = state.artifact_status
                    if status is None and state.artifact_fail_after is not None:
                        if len(state.artifact_calls) > state.artifact_fail_after:
                            status = (500, "INTERNAL_ERROR")
                    if status is None:
                        meta = {
                            "id": f"artifact-{len(state.accepted_artifacts) + 1}",
                            "name": name,
                            "size": len(body),
                        }
                        state.accepted_artifacts.append(meta)
                if status is not None:
                    self._err(*status)
                else:
                    self._json(201, meta)
                return

            if action == "result":
                payload = json.loads(body.decode("utf-8"))
                with state.lock:
                    state.result_calls.append(payload)
                    status = state.result_status
                    if status is None:
                        state.accepted_results.append(payload)
                if status is not None:
                    self._err(*status)
                else:
                    self._empty(204)
                return

            self._err(404, "NOT_FOUND")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


def _shutdown(srv: ThreadingHTTPServer) -> None:
    srv.shutdown()
    srv.server_close()


_SLEEP_STEP = {
    "executable": sys.executable,
    "args": ["-c", "import time; time.sleep(30)"],
    "timeout_seconds": 60,
}


class HubRunnerResilienceTests(unittest.TestCase):
    # ---- 1. Heartbeat terminal statuses (409 STALE / 401 / 410) ----

    def test_heartbeat_terminal_status_aborts_and_skips_stale_upload(self) -> None:
        for status, hub_code in ((409, "STALE_ATTEMPT"), (401, "UNAUTHENTICATED"), (410, "ATTEMPT_GONE")):
            with self.subTest(status=status):
                pipeline = {"version": 1, "steps": [dict(_SLEEP_STEP)]}
                srv, stub, url = _start_stub(pipeline)
                try:
                    with tempfile.TemporaryDirectory() as td:
                        cfg = _make_cfg(Path(td))
                        stub.heartbeat_status = (status, hub_code)
                        client = HubClient(url, token=_RUNNER_TOKEN)
                        started = time.monotonic()
                        res = hr.run_once(cfg, client, heartbeat_seconds=0.1)
                        elapsed = time.monotonic() - started

                        self.assertGreaterEqual(stub.heartbeat_calls, 1)
                        self.assertEqual(res["state"], "failed")
                        self.assertEqual(res["error_code"], f"HUB_{hub_code}")
                        # The 30s sleep must have been terminated, not awaited.
                        self.assertLess(elapsed, 10.0)
                        # Old results/logs/artifacts must never be uploaded.
                        self.assertEqual(stub.result_calls, [])
                        self.assertEqual(stub.artifact_calls, [])
                finally:
                    _shutdown(srv)

    def test_heartbeat_does_not_retry_terminal_and_does_not_crash_on_transient(self) -> None:
        cancel = threading.Event()

        class _TerminalClient:
            def __init__(self) -> None:
                self.calls = 0

            def heartbeat_attempt(self, attempt_id: str, *, fencing_token: int) -> dict:
                self.calls += 1
                raise RuntimeFailure(
                    "[STALE_ATTEMPT] gone",
                    code="HUB_STALE_ATTEMPT",
                    source="hub",
                    retryable=False,
                    details={"http_status": 409},
                )

        class _TransientClient:
            def __init__(self) -> None:
                self.calls = 0

            def heartbeat_attempt(self, attempt_id: str, *, fencing_token: int) -> dict:
                self.calls += 1
                raise RuntimeFailure(
                    "offline",
                    code="HUB_UNREACHABLE",
                    source="hub",
                    retryable=True,
                    details={"http_status": None},
                )

        terminal_client = _TerminalClient()
        hb = hr._HeartbeatThread(terminal_client, _ATTEMPT_ID, _FENCING, cancel, interval_seconds=0.05)
        deadline = time.monotonic() + 2.0
        while not hb.terminal and time.monotonic() < deadline:
            time.sleep(0.02)
        hb.stop()
        self.assertTrue(hb.terminal)
        self.assertTrue(cancel.is_set())
        self.assertEqual(hb.terminal_error[0], "HUB_STALE_ATTEMPT")
        self.assertEqual(terminal_client.calls, 1)  # no infinite retry

        cancel2 = threading.Event()
        transient_client = _TransientClient()
        hb2 = hr._HeartbeatThread(transient_client, _ATTEMPT_ID, _FENCING, cancel2, interval_seconds=0.05)
        time.sleep(0.3)
        hb2.stop()
        self.assertFalse(hb2.terminal)
        self.assertFalse(cancel2.is_set())
        self.assertGreaterEqual(transient_client.calls, 2)  # keeps polling

    # ---- 2. Lease expired / attempt reclaimed ----

    def test_reclaimed_attempt_rejects_start_logs_result_without_fake_success(self) -> None:
        # start rejected
        pipeline = {"version": 1, "steps": []}
        srv, stub, url = _start_stub(pipeline)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.start_status = (409, "STALE_ATTEMPT")
                stub.result_status = (409, "STALE_ATTEMPT")
                res = hr.run_once(cfg, HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_STALE_ATTEMPT")
                self.assertEqual(stub.accepted_results, [])
        finally:
            _shutdown(srv)

        # logs rejected mid-attempt; final result also rejected
        srv, stub, url = _start_stub(pipeline)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.logs_status = (410, "ATTEMPT_GONE")
                stub.result_status = (410, "ATTEMPT_GONE")
                res = hr.run_once(cfg, HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_ATTEMPT_GONE")
                self.assertEqual(stub.accepted_results, [])
                self.assertEqual(stub.log_calls, [])
        finally:
            _shutdown(srv)

        # clean local run, but the result is rejected because the lease was reclaimed
        srv, stub, url = _start_stub(pipeline)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.result_status = (410, "ATTEMPT_GONE")
                res = hr.run_once(cfg, HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_ATTEMPT_GONE")
                self.assertEqual(stub.accepted_results, [])
                self.assertEqual(len(stub.result_calls), 1)
        finally:
            _shutdown(srv)

    # ---- 3. cancel_requested ----

    def test_cancel_requested_terminates_step_and_reports_canceled(self) -> None:
        pipeline = {"version": 1, "steps": [dict(_SLEEP_STEP)]}
        srv, stub, url = _start_stub(pipeline)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.heartbeat_cancel = True
                started = time.monotonic()
                res = hr.run_once(cfg, HubClient(url, token=_RUNNER_TOKEN), heartbeat_seconds=0.1)
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 10.0)  # 30s child was killed
                self.assertEqual(res["state"], "canceled")
                self.assertNotEqual(res["state"], "failed")
                self.assertEqual(stub.accepted_results[-1]["state"], "canceled")
        finally:
            _shutdown(srv)

    def test_terminate_proc_tree_windows_and_posix_branches(self) -> None:
        class _FakeProc:
            pid = 4242

            def __init__(self) -> None:
                self.killed = False

            def poll(self):
                return None

            def kill(self) -> None:
                self.killed = True

        # Windows: taskkill /F /T /PID
        proc = _FakeProc()
        with mock.patch.object(hr.subprocess, "run") as run_mock:
            run_mock.return_value = mock.Mock(returncode=0)
            with mock.patch.object(hr.os, "name", "nt"):
                hr._terminate_proc_tree(proc)  # type: ignore[arg-type]
        argv = run_mock.call_args[0][0]
        self.assertIn("taskkill", argv[0].lower())
        self.assertIn("/T", argv)
        self.assertIn(str(proc.pid), argv)

        # POSIX: killpg(SIGKILL)
        proc2 = _FakeProc()
        with (
            mock.patch.object(hr.os, "name", "posix"),
            mock.patch.object(hr.os, "getpgid", create=True, return_value=99) as getpgid_mock,
            mock.patch.object(hr.os, "killpg", create=True) as killpg_mock,
            mock.patch.object(hr.signal, "SIGKILL", 9, create=True),
        ):
            hr._terminate_proc_tree(proc2)  # type: ignore[arg-type]
        getpgid_mock.assert_called_once_with(proc2.pid)
        killpg_mock.assert_called_once_with(99, 9)

        # Already-exited process is left alone.
        proc3 = _FakeProc()
        proc3.poll = lambda: 0  # type: ignore[assignment]
        with mock.patch.object(hr.subprocess, "run") as run_mock2:
            hr._terminate_proc_tree(proc3)  # type: ignore[arg-type]
        run_mock2.assert_not_called()

    # ---- 4. Outage / transient connection failures ----

    def test_run_loop_survives_claim_outage_and_recovers(self) -> None:
        stop = threading.Event()

        class _FlakyClaimClient:
            def __init__(self) -> None:
                self.claim_calls = 0

            def claim_job(self):
                self.claim_calls += 1
                if self.claim_calls <= 2:
                    raise RuntimeFailure(
                        "offline",
                        code="HUB_UNREACHABLE",
                        source="hub",
                        retryable=True,
                        details={"server_url": "http://127.0.0.1:1"},
                    )
                stop.set()
                return None

        fake = _FlakyClaimClient()
        settings = RunnerSettings(server_url="http://127.0.0.1:1", token=_RUNNER_TOKEN)
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            with (
                mock.patch.object(hr, "load_runner_settings", return_value=settings),
                mock.patch.object(hr, "HubClient", lambda *a, **k: fake),
            ):
                out = hr.run_loop(cfg, stop_event=stop, poll_seconds=0.01)
        self.assertEqual(fake.claim_calls, 3)
        self.assertEqual(out["polls"], 3)
        self.assertEqual(out["executed_count"], 0)

    def test_run_loop_does_not_swallow_non_retryable_claim_errors(self) -> None:
        class _BadClient:
            def claim_job(self):
                raise RuntimeFailure("bad token", code="HUB_UNAUTHENTICATED", source="hub", retryable=False)

        settings = RunnerSettings(server_url="http://127.0.0.1:1", token=_RUNNER_TOKEN)
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            with (
                mock.patch.object(hr, "load_runner_settings", return_value=settings),
                mock.patch.object(hr, "HubClient", lambda *a, **k: _BadClient()),
            ):
                with self.assertRaises(RuntimeFailure):
                    hr.run_loop(cfg, stop_event=threading.Event(), poll_seconds=0.01)

    # ---- 5. Artifact upload failures ----

    def _run_artifacts(self, artifact_paths, source_files, configure=None, **kwargs):
        pipeline = {"version": 1, "steps": [], "artifact_paths": list(artifact_paths)}
        srv, stub, url = _start_stub(pipeline, source_files)
        try:
            if configure is not None:
                configure(stub)
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                res = hr.run_once(cfg, HubClient(url, token=_RUNNER_TOKEN), **kwargs)
            return res, stub
        finally:
            _shutdown(srv)

    def test_artifact_server_rejection_fails_job(self) -> None:
        res, stub = self._run_artifacts(
            ["out.bin"],
            {"out.bin": b"payload"},
            lambda s: setattr(s, "artifact_status", (413, "PAYLOAD_TOO_LARGE")),
        )
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["error_code"], "HUB_PAYLOAD_TOO_LARGE")
        self.assertEqual(stub.accepted_artifacts, [])
        self.assertEqual(stub.accepted_results[-1]["state"], "failed")

    def test_artifact_too_large_fails_before_upload(self) -> None:
        with mock.patch.object(hr, "MAX_ATTACHMENT_BYTES", 4):
            res, stub = self._run_artifacts(["out.bin"], {"out.bin": b"0123456789"})
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["error_code"], "ARTIFACT_TOO_LARGE")
        self.assertEqual(stub.artifact_calls, [])
        self.assertEqual(stub.accepted_results[-1]["state"], "failed")

    def test_artifact_invalid_path_fails_with_explicit_code(self) -> None:
        res, stub = self._run_artifacts(["../escape.bin"], {"escape.bin": b"x"})
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["error_code"], "HUB_UNSAFE_PATH")
        self.assertEqual(stub.artifact_calls, [])

        res2, stub2 = self._run_artifacts(["/abs.bin"], {"abs.bin": b"x"})
        self.assertEqual(res2["state"], "failed")
        self.assertEqual(res2["error_code"], "HUB_UNSAFE_PATH")
        self.assertEqual(stub2.artifact_calls, [])

    def test_partial_artifact_upload_never_reported_as_success(self) -> None:
        res, stub = self._run_artifacts(
            ["a.bin", "b.bin"],
            {"a.bin": b"aaa", "b.bin": b"bbb"},
            lambda s: setattr(s, "artifact_fail_after", 1),
        )
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["error_code"], "HUB_INTERNAL_ERROR")
        self.assertEqual(len(stub.accepted_artifacts), 1)
        self.assertEqual(len(stub.artifact_calls), 2)
        self.assertEqual(stub.accepted_results[-1]["state"], "failed")


if __name__ == "__main__":
    unittest.main()
