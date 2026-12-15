"""Deterministic L6 operations/governance fault matrix for Hub, Runner and deployments.

Everything here is hardware-free: runner steps are short local Python processes,
Hub/deployment peers are in-process HTTP stubs bound to 127.0.0.1, and transport
failures are injected by closing sockets or monkeypatching ``urlopen``.

The suite intentionally complements (not replaces) ``test_hub_runner_resilience``:
that file already covers heartbeat 401/409/410, cancel, artifact rejection,
partial uploads and claim outages.  This file adds runner restart/lease
re-take, real socket reset/timeout mapping, truncated responses, token rotation,
deployment duplicate/concurrent/reconcile/rollback/cancel CAS semantics and
workspace/audit retention.
"""

from __future__ import annotations

import io
import json
import re
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vision_cli import hub_client as hc
from vision_cli import hub_runner as hr
from vision_cli.config import RuntimeConfig
from vision_cli.domains import hub as hub_dom
from vision_cli.errors import ConflictError, RuntimeFailure, ValidationError

_RUNNER_TOKEN = "runner-token"
_USER_TOKEN = "user-token"
_FENCING_A = 1
_FENCING_B = 2
_ATTEMPT_A = "attempt-alpha"
_ATTEMPT_B = "attempt-beta"
_ENV_ID = "11111111-2222-4333-8444-555555555555"
_REL_1 = "aaaaaaaa-2222-4333-8444-555555555555"
_REL_2 = "bbbbbbbb-2222-4333-8444-555555555555"
_PROJECT_ID = "cccccccc-2222-4333-8444-555555555555"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_cfg(root: Path) -> RuntimeConfig:
    base = root / "cfg"
    bin_dir = base / "bin"
    (bin_dir / "Com_dll").mkdir(parents=True, exist_ok=True)
    proj_dir = base / "projects"
    state_dir = base / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


def _tar_bytes(files: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in (files or {}).items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _shutdown(srv: ThreadingHTTPServer) -> None:
    srv.shutdown()
    srv.server_close()


def _hub_error_body(code: str, message: str = "stub rejection") -> bytes:
    return json.dumps(
        {"error": {"code": code, "message": message, "request_id": "stub-req", "details": {}}},
        ensure_ascii=False,
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# Runner-protocol stub
# ---------------------------------------------------------------------------


class _RunnerStubState:
    """Mutable behaviour/counters for the ``/api/v1/runner/*`` stub."""

    def __init__(
        self,
        *,
        pipeline: dict | None = None,
        source_files: dict[str, bytes] | None = None,
        attempts: list[tuple[str, int]] | None = None,
    ) -> None:
        self.lock = threading.RLock()
        self.accepted_tokens = {_RUNNER_TOKEN}
        self.pipeline = pipeline or {"version": 1, "steps": []}
        self.source_tars: dict[str, bytes] = {
            aid: _tar_bytes(source_files or {}) for aid, _ in (attempts or [(_ATTEMPT_A, _FENCING_A)])
        }
        self.attempt_queue: list[tuple[str, int]] = list(attempts or [(_ATTEMPT_A, _FENCING_A)])
        self.attempts: dict[str, int] = {}

        self.claim_calls = 0
        self.claim_http_calls = 0
        self.source_calls = 0
        self.start_calls = 0
        self.heartbeat_calls = 0
        self.log_calls: list[dict] = []
        self.result_calls: list[dict] = []
        self.accepted_results: list[dict] = []
        self.result_fencing: list[int] = []
        self.artifact_calls: list[str] = []
        self.accepted_artifacts: list[dict] = []

        # attempt -> ("reset",) | ("status", http_status, hub_code)
        self.source_behaviour: dict[str, tuple] = {}
        self.start_behaviour: dict[str, tuple] = {}
        # attempt -> queue of ("ok", cancel) | ("reset",) | ("status", status, code)
        self.heartbeat_behaviour: dict[str, list[tuple]] = {}
        # attempt -> ("accept",) | ("status", status, code) | ("reset",)
        self.result_behaviour: dict[str, tuple] = {}
        # attempt -> {"accept": n, "reset": bool, "status": (code, hub_code), "raw": bytes}
        self.artifact_behaviour: dict[str, dict] = {}

    def take_attempt(self) -> tuple[str, int] | None:
        with self.lock:
            if not self.attempt_queue:
                return None
            aid, fencing = self.attempt_queue.pop(0)
            self.attempts[aid] = fencing
            return aid, fencing


def _start_runner_stub(
    *,
    pipeline: dict | None = None,
    source_files: dict[str, bytes] | None = None,
    attempts: list[tuple[str, int]] | None = None,
):
    state = _RunnerStubState(pipeline=pipeline, source_files=source_files, attempts=attempts)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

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
            raw = _hub_error_body(hub_code)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _empty(self, status: int = 204) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def _auth(self) -> bool:
            if self.headers.get("Authorization") in {f"Bearer {t}" for t in state.accepted_tokens}:
                return True
            self._err(401, "UNAUTHENTICATED")
            return False

        def _reset(self) -> None:
            # Abort the TCP connection without a response: urllib maps this to
            # ConnectionResetError/RemoteDisconnected (OSError).
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.connection.close()
            except OSError:
                pass

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            m = re.fullmatch(r"/api/v1/runner/attempts/([^/]+)/source", path)
            if not m:
                self._err(404, "NOT_FOUND")
                return
            aid = m.group(1)
            if not self._auth():
                return
            with state.lock:
                state.source_calls += 1
                behaviour = state.source_behaviour.get(aid)
            if behaviour and behaviour[0] == "reset":
                self._reset()
                return
            if behaviour and behaviour[0] == "status":
                self._err(int(behaviour[1]), str(behaviour[2]))
                return
            raw = state.source_tars.get(aid, _tar_bytes({}))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-tar")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            body = self._body()

            if path == "/api/v1/runner/claim":
                with state.lock:
                    state.claim_http_calls += 1
                if not self._auth():
                    return
                with state.lock:
                    state.claim_calls += 1
                taken = state.take_attempt()
                if taken is None:
                    self._empty(204)
                    return
                aid, fencing = taken
                self._json(
                    200,
                    {
                        "id": f"job-{aid}",
                        "repository_id": "repo-0001",
                        "commit_oid": "0" * 40,
                        "pipeline_path": ".hub/pipeline.json",
                        "attempt_detail": {"id": aid, "fencing_token": fencing},
                        "pipeline_json": json.dumps(state.pipeline, ensure_ascii=False),
                    },
                )
                return

            m = re.fullmatch(r"/api/v1/runner/attempts/([^/]+)/(start|heartbeat|logs|artifacts|result)", path)
            if not m:
                self._err(404, "NOT_FOUND")
                return
            aid, action = m.group(1), m.group(2)
            if not self._auth():
                return
            expected = state.attempts.get(aid)
            if expected is None:
                self._err(404, "NOT_FOUND")
                return
            fencing = int(self.headers.get("X-Fencing-Token", "0") or "0")
            if fencing != expected:
                self._err(409, "STALE_ATTEMPT")
                return

            if action == "start":
                with state.lock:
                    state.start_calls += 1
                    behaviour = state.start_behaviour.get(aid)
                if behaviour and behaviour[0] == "status":
                    self._err(int(behaviour[1]), str(behaviour[2]))
                else:
                    self._empty(204)
                return

            if action == "heartbeat":
                with state.lock:
                    state.heartbeat_calls += 1
                    queue = state.heartbeat_behaviour.get(aid) or []
                    behaviour = queue.pop(0) if queue else ("ok", False)
                if behaviour[0] == "reset":
                    self._reset()
                    return
                if behaviour[0] == "status":
                    self._err(int(behaviour[1]), str(behaviour[2]))
                    return
                self._json(200, {"cancel_requested": bool(behaviour[1])})
                return

            if action == "logs":
                with state.lock:
                    state.log_calls.append(json.loads(body.decode("utf-8")))
                self._empty(204)
                return

            if action == "artifacts":
                name = self.headers.get("X-Artifact-Name", "artifact.bin")
                with state.lock:
                    state.artifact_calls.append(name)
                    behaviour = dict(state.artifact_behaviour.get(aid) or {})
                    count = len(state.artifact_calls)
                    if behaviour.get("status"):
                        status_code, hub_code = behaviour["status"]
                    elif behaviour.get("reset") and count > int(behaviour.get("accept", 0)):
                        status_code, hub_code = None, None
                    else:
                        status_code, hub_code = None, None
                    if status_code is None and not (behaviour.get("reset") and count > int(behaviour.get("accept", 0))):
                        meta = {
                            "id": f"artifact-{len(state.accepted_artifacts) + 1}",
                            "name": name,
                            "size": len(body),
                        }
                        state.accepted_artifacts.append(meta)
                if behaviour.get("reset") and count > int(behaviour.get("accept", 0)):
                    self._reset()
                    return
                if status_code is not None:
                    self._err(int(status_code), str(hub_code))
                    return
                if behaviour.get("raw") is not None:
                    raw = bytes(behaviour["raw"])
                    self.send_response(201)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self._json(201, meta)
                return

            if action == "result":
                payload = json.loads(body.decode("utf-8"))
                with state.lock:
                    state.result_calls.append(payload)
                    state.result_fencing.append(fencing)
                    behaviour = state.result_behaviour.get(aid) or ("accept",)
                if behaviour[0] == "reset":
                    self._reset()
                    return
                if behaviour[0] == "status":
                    self._err(int(behaviour[1]), str(behaviour[2]))
                    return
                with state.lock:
                    state.accepted_results.append(payload)
                    state.attempts.pop(aid, None)
                self._empty(204)
                return

            self._err(404, "NOT_FOUND")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


_SLEEP_STEP = {
    "executable": sys.executable,
    "args": ["-c", "import time; time.sleep(30)"],
    "timeout_seconds": 60,
}


class _RunnerCrash(BaseException):
    """Simulates a runner process dying before it can report an attempt result."""


class _CrashingRunnerClient(hc.HubClient):
    def finish_attempt(self, *args, **kwargs):  # type: ignore[override]
        raise _RunnerCrash()


# ---------------------------------------------------------------------------
# Runner restart / lease re-take / transport / token / artifact / retention
# ---------------------------------------------------------------------------


class RunnerFaultMatrixTests(unittest.TestCase):
    def test_runner_restart_reclaims_with_new_fencing_and_never_replays_old_result(self) -> None:
        srv, stub, url = _start_runner_stub(
            attempts=[(_ATTEMPT_A, _FENCING_A), (_ATTEMPT_B, _FENCING_B)]
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                # First "process" claims alpha, runs, then dies before reporting.
                crashing = _CrashingRunnerClient(url, token=_RUNNER_TOKEN)
                with self.assertRaises(_RunnerCrash):
                    hr.run_once(cfg, crashing)

                self.assertEqual(stub.claim_calls, 1)
                self.assertEqual(stub.result_calls, [])
                self.assertEqual(stub.accepted_results, [])

                # Lease for alpha is gone. A stale replay must be rejected.
                stub.result_behaviour[_ATTEMPT_A] = ("status", 410, "ATTEMPT_GONE")
                stale = hc.HubClient(url, token=_RUNNER_TOKEN)
                with self.assertRaises(RuntimeFailure) as ctx:
                    stale.finish_attempt(_ATTEMPT_A, fencing_token=_FENCING_A, state="succeeded")
                self.assertEqual(ctx.exception.code, "HUB_ATTEMPT_GONE")
                self.assertEqual((ctx.exception.details or {}).get("http_status"), 410)

                # Restarted runner claims beta with fencing 2 and succeeds.
                restarted = hc.HubClient(url, token=_RUNNER_TOKEN)
                res = hr.run_once(cfg, restarted)
                self.assertTrue(res["claimed"])
                self.assertEqual(res["attempt_id"], _ATTEMPT_B)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(stub.result_fencing[-1], _FENCING_B)
                self.assertEqual(stub.accepted_results[-1]["state"], "succeeded")
                self.assertEqual(len(stub.accepted_results), 1)
        finally:
            _shutdown(srv)

    def test_heartbeat_socket_reset_and_500_recover_then_cancel(self) -> None:
        pipeline = {"version": 1, "steps": [dict(_SLEEP_STEP)]}
        srv, stub, url = _start_runner_stub(pipeline=pipeline)
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.heartbeat_behaviour[_ATTEMPT_A] = [
                    ("reset",),
                    ("status", 500, "INTERNAL_ERROR"),
                    ("ok", True),
                ]
                started = time.monotonic()
                res = hr.run_once(cfg, hc.HubClient(url, token=_RUNNER_TOKEN), heartbeat_seconds=0.1)
                elapsed = time.monotonic() - started

                self.assertGreaterEqual(stub.heartbeat_calls, 3)
                self.assertEqual(res["state"], "canceled")
                self.assertLess(elapsed, 10.0)
                self.assertEqual(stub.accepted_results[-1]["state"], "canceled")
        finally:
            _shutdown(srv)

    def test_expired_token_fails_fast_then_rotated_token_recovers(self) -> None:
        srv, stub, url = _start_runner_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                # Hub only accepts the rotated credential.
                stub.accepted_tokens = {"rotated-runner-token"}
                with self.assertRaises(RuntimeFailure) as ctx:
                    hr.run_loop(
                        cfg,
                        server=url,
                        runner_token="expired-runner-token",
                        stop_event=threading.Event(),
                        poll_seconds=0.01,
                    )
                self.assertEqual(ctx.exception.code, "HUB_UNAUTHENTICATED")
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(stub.claim_http_calls, 1)  # no infinite 401 loop

                out = hr.run_loop(
                    cfg,
                    server=url,
                    runner_token="rotated-runner-token",
                    once=True,
                )
                # The queued attempt was not consumed by the rejected claim.
                self.assertTrue(out["claimed"])
                self.assertEqual(out["state"], "succeeded")
                self.assertEqual(stub.accepted_results[-1]["state"], "succeeded")
        finally:
            _shutdown(srv)

    def test_runner_credential_rotation_write_failure_keeps_previous_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            old = hc.RunnerSettings(server_url="http://hub.local", runner_id="r1", token="old-token")
            hc.save_runner_settings(cfg, old)
            new = hc.RunnerSettings(server_url="http://hub.local", runner_id="r1", token="new-token")
            with mock.patch.object(hc, "atomic_write_bytes", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    hc.save_runner_settings(cfg, new)
            loaded = hc.load_runner_settings(cfg)
            self.assertEqual(loaded.token, "old-token")

    def test_source_401_aborts_before_start_and_rejects_result(self) -> None:
        srv, stub, url = _start_runner_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.source_behaviour[_ATTEMPT_A] = ("status", 401, "UNAUTHENTICATED")
                stub.result_behaviour[_ATTEMPT_A] = ("status", 401, "UNAUTHENTICATED")
                res = hr.run_once(cfg, hc.HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_UNAUTHENTICATED")
                self.assertEqual(stub.start_calls, 0)
                self.assertEqual(stub.accepted_results, [])
                self.assertEqual(len(stub.result_calls), 1)
        finally:
            _shutdown(srv)

    def test_truncated_response_body_maps_to_retryable_unreachable(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # pragma: no cover
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                # Promise 1 KiB but send only 4 bytes, then half-close.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "1024")
                self.end_headers()
                self.wfile.write(b'{"a"')
                self.wfile.flush()
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                self.close_connection = True

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            client = hc.HubClient(f"http://127.0.0.1:{srv.server_port}", token=_RUNNER_TOKEN, timeout=5)
            with self.assertRaises(RuntimeFailure) as ctx:
                client.claim_job()
            self.assertEqual(ctx.exception.code, "HUB_UNREACHABLE")
            self.assertTrue(ctx.exception.retryable)
            self.assertEqual((ctx.exception.details or {}).get("path"), "/api/v1/runner/claim")
        finally:
            _shutdown(srv)

    def test_http_status_retryability_matrix(self) -> None:
        retryable_5xx_and_429 = ((429, "RATE_LIMITED"), (500, "INTERNAL_ERROR"), (502, "BAD_GATEWAY"),
                                 (503, "UNAVAILABLE"), (504, "GATEWAY_TIMEOUT"))
        for status, hub_code in retryable_5xx_and_429:
            with self.subTest(status=status):
                body = _hub_error_body(hub_code)
                error = urllib.error.HTTPError("http://hub.local/x", status, "err", {}, io.BytesIO(body))
                with mock.patch.object(hc.urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(RuntimeFailure) as ctx:
                        hc.HubClient("http://hub.local", token="t").request_json("POST", "/x", payload={})
                self.assertTrue(ctx.exception.retryable)
                self.assertEqual((ctx.exception.details or {}).get("http_status"), status)

        # 409 => ConflictError, 410 => terminal RuntimeFailure, 400 => ValidationError.
        cases = (
            (409, "REF_CONFLICT", ConflictError, None),
            (410, "ATTEMPT_GONE", RuntimeFailure, False),
            (400, "BAD_REQUEST", ValidationError, None),
            (401, "UNAUTHENTICATED", RuntimeFailure, False),
        )
        for status, hub_code, expected, retryable in cases:
            with self.subTest(status=status):
                body = _hub_error_body(hub_code)
                error = urllib.error.HTTPError("http://hub.local/x", status, "err", {}, io.BytesIO(body))
                with mock.patch.object(hc.urllib.request, "urlopen", side_effect=error):
                    with self.assertRaises(expected) as ctx:
                        hc.HubClient("http://hub.local", token="t").request_json("POST", "/x", payload={})
                if retryable is not None:
                    self.assertEqual(ctx.exception.retryable, retryable)

    def test_transport_timeout_and_reset_map_to_retryable_unreachable(self) -> None:
        for exc in (socket.timeout("timed out"), TimeoutError("timed out"), ConnectionResetError("reset"),
                    OSError("network down")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(hc.urllib.request, "urlopen", side_effect=exc):
                    with self.assertRaises(RuntimeFailure) as ctx:
                        hc.HubClient("http://hub.local", token="t").request_json("POST", "/x", payload={})
                self.assertEqual(ctx.exception.code, "HUB_UNREACHABLE")
                self.assertTrue(ctx.exception.retryable)

    def test_run_loop_retries_http_429_and_503_then_stops(self) -> None:
        # The stub claim always returns 204, but a delegating client injects two
        # real HTTP errors first so the transport mapping and loop retry path run.
        srv, stub, url = _start_runner_stub()
        stop = threading.Event()
        injected = [
            RuntimeFailure("rate", code="HUB_RATE_LIMITED", source="hub", retryable=True,
                           details={"http_status": 429}),
            RuntimeFailure("busy", code="HUB_INTERNAL_ERROR", source="hub", retryable=True,
                           details={"http_status": 503}),
        ]

        class _FlakyClient:
            def __init__(self) -> None:
                self.claim_calls = 0

            def claim_job(self):
                self.claim_calls += 1
                if self.claim_calls <= 2:
                    raise injected[self.claim_calls - 1]
                stop.set()
                return None

        fake = _FlakyClient()
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            with mock.patch.object(hr, "load_runner_settings",
                                   return_value=hc.RunnerSettings(server_url=url, token=_RUNNER_TOKEN)), \
                    mock.patch.object(hr, "HubClient", lambda *a, **k: fake):
                out = hr.run_loop(cfg, stop_event=stop, poll_seconds=0.01)
        self.assertEqual(fake.claim_calls, 3)
        self.assertEqual(out["polls"], 3)
        self.assertEqual(out["executed_count"], 0)

    def test_artifact_socket_reset_preserves_partial_audit_and_fails_job(self) -> None:
        pipeline = {"version": 1, "steps": [], "artifact_paths": ["a.bin", "b.bin"]}
        srv, stub, url = _start_runner_stub(pipeline=pipeline, source_files={"a.bin": b"aaa", "b.bin": b"bbb"})
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.artifact_behaviour[_ATTEMPT_A] = {"accept": 1, "reset": True}
                res = hr.run_once(cfg, hc.HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_UNREACHABLE")
                self.assertEqual(len(stub.accepted_artifacts), 1)
                self.assertEqual(len(stub.artifact_calls), 2)
                self.assertEqual(stub.accepted_results[-1]["state"], "failed")
                # Uploaded logs are retained as audit evidence even on failure.
                self.assertTrue(stub.log_calls)
        finally:
            _shutdown(srv)

    def test_artifact_non_json_response_fails_with_bad_response(self) -> None:
        pipeline = {"version": 1, "steps": [], "artifact_paths": ["out.bin"]}
        srv, stub, url = _start_runner_stub(pipeline=pipeline, source_files={"out.bin": b"payload"})
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.artifact_behaviour[_ATTEMPT_A] = {"raw": b"not-json"}
                res = hr.run_once(cfg, hc.HubClient(url, token=_RUNNER_TOKEN))
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["error_code"], "HUB_BAD_RESPONSE")
                self.assertEqual(stub.accepted_results[-1]["state"], "failed")
        finally:
            _shutdown(srv)

    def test_transient_result_delivery_failure_marks_failed_and_never_replays(self) -> None:
        srv, stub, url = _start_runner_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                stub.result_behaviour[_ATTEMPT_A] = ("status", 503, "INTERNAL_ERROR")
                out = hr.run_loop(
                    cfg,
                    server=url,
                    runner_token=_RUNNER_TOKEN,
                    max_jobs=1,
                    poll_seconds=0.01,
                )
                self.assertEqual(out["executed_count"], 1)
                executed = out["executed"][0]
                self.assertEqual(executed["state"], "failed")
                self.assertEqual(executed["error_code"], "HUB_INTERNAL_ERROR")
                self.assertEqual(len(stub.result_calls), 1)
                self.assertEqual(stub.accepted_results, [])

                # A later poll must not replay the failed result.
                idle = hr.run_loop(cfg, server=url, runner_token=_RUNNER_TOKEN, once=True)
                self.assertFalse(idle["claimed"])
                self.assertEqual(len(stub.result_calls), 1)
        finally:
            _shutdown(srv)

    def test_runner_workspace_retention_is_explicit(self) -> None:
        srv, stub, url = _start_runner_stub(attempts=[(_ATTEMPT_A, _FENCING_A), (_ATTEMPT_B, _FENCING_B)])
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = _make_cfg(Path(td))
                client = hc.HubClient(url, token=_RUNNER_TOKEN)
                hr.run_once(cfg, client)
                root = cfg.state_dir / "hub_runner"
                self.assertFalse((root / _ATTEMPT_A).exists())
                hr.run_once(cfg, client, keep_workspace=True)
                self.assertTrue((root / _ATTEMPT_B).is_dir())
                # Logs remain visible server-side as audit evidence.
                self.assertTrue(stub.log_calls)
        finally:
            _shutdown(srv)


# ---------------------------------------------------------------------------
# Deployment governance stub (Release/Environment/Deployment schema)
# ---------------------------------------------------------------------------


class _DeploymentStubState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.token = _USER_TOKEN
        self.environments: dict[str, dict] = {
            _ENV_ID: {
                "id": _ENV_ID,
                "project_id": _PROJECT_ID,
                "slug": "line-1",
                "name": "line-1",
                "state": "active",
                "version": 1,
                "target_platform": "windows-x64",
                "target_labels": {"line": "line-1"},
                "current_release_id": None,
                "previous_release_id": None,
            }
        }
        self.releases: dict[str, dict] = {
            _REL_1: {"id": _REL_1, "version_label": "v1.0.0", "commit_oid": "1" * 40,
                     "build_job_id": "job-v1", "state": "ready", "version": 1},
            _REL_2: {"id": _REL_2, "version_label": "v2.0.0", "commit_oid": "2" * 40,
                     "build_job_id": "job-v2", "state": "ready", "version": 1},
        }
        self.deployments: dict[str, dict] = {}
        self.create_calls: list[dict] = []
        self.rollback_calls: list[dict] = []
        self.cancel_calls: list[dict] = []
        self.reconcile_calls: list[dict] = []
        self.create_state = "queued"
        self.auto_previous: str | None = None

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4()}"

    def active_for_env(self, env_id: str) -> dict | None:
        for dep in self.deployments.values():
            if dep.get("environment_id") == env_id and dep.get("state") in {"queued", "running", "canceling"}:
                return dep
        return None

    def create(self, env: dict, release_id: str, *, action: str = "deploy",
               previous_release_id: str | None = None) -> dict:
        dep = {
            "id": self._new_id("dep"),
            "environment_id": env["id"],
            "release_id": release_id,
            "previous_release_id": previous_release_id if previous_release_id is not None else env.get("current_release_id"),
            "action": action,
            "state": self.create_state,
            "version": 1,
            "job_id": "",
            "error_code": "",
            "error_message": "",
        }
        self.deployments[dep["id"]] = dep
        return dep


def _start_deployment_stub():
    state = _DeploymentStubState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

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
            raw = _hub_error_body(hub_code)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def _auth(self) -> bool:
            if self.headers.get("Authorization") == f"Bearer {state.token}":
                return True
            self._err(401, "UNAUTHENTICATED")
            return False

        def _cas(self, obj: dict) -> bool:
            if self.headers.get("If-Match") != f'"v{obj["version"]}"':
                self._err(409, "VERSION_CONFLICT")
                return False
            return True

        def do_GET(self) -> None:
            if not self._auth():
                return
            path = urllib.parse.urlsplit(self.path).path
            m = re.fullmatch(r"/api/v1/environments/([^/]+)", path)
            if m:
                env = state.environments.get(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND")
                else:
                    self._json(200, env)
                return
            m = re.fullmatch(r"/api/v1/releases/([^/]+)", path)
            if m:
                rel = state.releases.get(m.group(1))
                if not rel:
                    self._err(404, "NOT_FOUND")
                else:
                    self._json(200, rel)
                return
            m = re.fullmatch(r"/api/v1/deployments/([^/]+)", path)
            if m:
                dep = state.deployments.get(m.group(1))
                if not dep:
                    self._err(404, "NOT_FOUND")
                else:
                    self._json(200, dep)
                return
            self._err(404, "NOT_FOUND")

        def do_POST(self) -> None:
            if not self._auth():
                return
            path = urllib.parse.urlsplit(self.path).path
            body = self._body()

            m = re.fullmatch(r"/api/v1/environments/([^/]+)/deployments", path)
            if m:
                env = state.environments.get(m.group(1))
                if not env:
                    self._err(404, "NOT_FOUND")
                    return
                req = json.loads(body.decode("utf-8"))
                with state.lock:
                    state.create_calls.append(req)
                    if state.active_for_env(env["id"]) is not None:
                        self._err(409, "ACTIVE_DEPLOYMENT")
                        return
                    dep = state.create(env, str(req["release_id"]))
                self._json(201, dep)
                return

            m = re.fullmatch(r"/api/v1/deployments/([^/]+)/(cancel|rollback|reconcile)", path)
            if not m:
                self._err(404, "NOT_FOUND")
                return
            dep_id, action = m.group(1), m.group(2)
            dep = state.deployments.get(dep_id)
            if not dep:
                self._err(404, "NOT_FOUND")
                return
            if not self._cas(dep):
                return
            req = json.loads(body.decode("utf-8")) if body else {}

            if action == "cancel":
                with state.lock:
                    state.cancel_calls.append({"deployment_id": dep_id, "version": dep["version"]})
                    if dep["state"] in {"canceled", "rolled_back"}:
                        self._json(200, dep)  # idempotent terminal state
                        return
                    if dep["state"] in {"succeeded", "failed"}:
                        self._err(409, "INVALID_STATE")
                        return
                    dep["state"] = "canceled"
                    dep["version"] += 1
                self._json(200, dep)
                return

            if action == "rollback":
                with state.lock:
                    state.rollback_calls.append({"deployment_id": dep_id, "version": dep["version"]})
                    if dep["state"] != "succeeded":
                        self._err(409, "INVALID_STATE")
                        return
                    target = dep.get("previous_release_id") or state.auto_previous
                    if not target:
                        self._err(409, "NO_PREVIOUS_RELEASE")
                        return
                    rb = state.create(
                        state.environments[dep["environment_id"]],
                        str(target),
                        action="rollback",
                        previous_release_id=dep.get("release_id"),
                    )
                self._json(201, rb)
                return

            if action == "reconcile":
                observed = str(req.get("observed") or "")
                release_id = req.get("release_id")
                with state.lock:
                    state.reconcile_calls.append(
                        {"deployment_id": dep_id, "observed": observed, "release_id": release_id,
                         "version": dep["version"]}
                    )
                    if observed not in {"succeeded", "failed", "canceled", "unknown"}:
                        self._err(400, "INVALID_OBSERVED_STATE")
                        return
                    if observed == dep["state"] and (release_id is None or release_id == dep["release_id"]):
                        self._json(200, dep)  # idempotent: no version bump
                        return
                    dep["state"] = observed
                    if release_id is not None:
                        dep["release_id"] = str(release_id)
                    dep["version"] += 1
                    if observed == "succeeded":
                        env = state.environments[dep["environment_id"]]
                        env["previous_release_id"] = env.get("current_release_id")
                        env["current_release_id"] = dep["release_id"]
                self._json(200, dep)
                return

            self._err(404, "NOT_FOUND")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state, f"http://127.0.0.1:{srv.server_port}"


class DeploymentGovernanceFaultTests(unittest.TestCase):
    def _cfg(self, root: Path) -> RuntimeConfig:
        return _make_cfg(root)

    def test_duplicate_deploy_conflict_then_recovery(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                first = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                with self.assertRaises(ConflictError) as ctx:
                    hub_dom.hub_release_deploy(
                        cfg, _ENV_ID, release_id=_REL_2, server=url, token=_USER_TOKEN, apply=True
                    )
                self.assertEqual(ctx.exception.code, "HUB_ACTIVE_DEPLOYMENT")
                self.assertEqual(len(state.deployments), 1)
                self.assertEqual(len(state.create_calls), 2)

                # Once the first deployment is terminal a new one is accepted.
                state.deployments[first["id"]]["state"] = "succeeded"
                second = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_2, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                self.assertNotEqual(first["id"], second["id"])
                self.assertEqual(len(state.deployments), 2)
        finally:
            _shutdown(srv)

    def test_concurrent_duplicate_deploys_create_exactly_one(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                barrier = threading.Barrier(2)

                def deploy() -> str:
                    barrier.wait(timeout=5)
                    try:
                        hub_dom.hub_release_deploy(
                            cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                        )
                        return "created"
                    except ConflictError as exc:
                        return f"conflict:{exc.code}"

                with ThreadPoolExecutor(max_workers=2) as pool:
                    outcomes = sorted(pool.map(lambda _: deploy(), range(2)))
                self.assertEqual(outcomes, ["conflict:HUB_ACTIVE_DEPLOYMENT", "created"])
                self.assertEqual(len(state.deployments), 1)
                self.assertEqual(len(state.create_calls), 2)
        finally:
            _shutdown(srv)

    def test_reconcile_preview_apply_and_idempotency(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                state.create_state = "unknown"
                dep = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]

                preview = hub_dom.hub_deployment_reconcile(
                    cfg, dep["id"], observed="succeeded", release_id=_REL_1,
                    server=url, token=_USER_TOKEN, apply=False,
                )
                self.assertFalse(preview.data["applied"])
                self.assertEqual(state.reconcile_calls, [])

                applied = hub_dom.hub_deployment_reconcile(
                    cfg, dep["id"], observed="succeeded", release_id=_REL_1,
                    server=url, token=_USER_TOKEN, apply=True,
                ).data["deployment"]
                self.assertEqual(applied["state"], "succeeded")
                self.assertEqual(applied["version"], 2)

                # Repeating the same observation is idempotent (no version bump).
                again = hub_dom.hub_deployment_reconcile(
                    cfg, dep["id"], observed="succeeded", release_id=_REL_1,
                    server=url, token=_USER_TOKEN, apply=True,
                ).data["deployment"]
                self.assertEqual(again["version"], 2)
                self.assertEqual(len(state.reconcile_calls), 2)

                # A stale explicit CAS version is rejected.
                with self.assertRaises(ConflictError) as ctx:
                    hub_dom.hub_deployment_reconcile(
                        cfg, dep["id"], observed="failed", version=1,
                        server=url, token=_USER_TOKEN, apply=True,
                    )
                self.assertEqual(ctx.exception.code, "HUB_VERSION_CONFLICT")
        finally:
            _shutdown(srv)

    def test_rollback_preview_apply_and_stale_cas(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                state.create_state = "succeeded"
                state.environments[_ENV_ID]["current_release_id"] = _REL_2
                dep = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_2, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                # Model the server's own previous/current pointers.
                state.deployments[dep["id"]]["previous_release_id"] = _REL_1
                dep = dict(state.deployments[dep["id"]])

                preview = hub_dom.hub_deployment_rollback(
                    cfg, dep["id"], server=url, token=_USER_TOKEN, apply=False
                )
                self.assertFalse(preview.data["applied"])
                self.assertEqual(preview.data["target_previous_release_id"], _REL_1)
                self.assertEqual(state.rollback_calls, [])

                rb = hub_dom.hub_deployment_rollback(
                    cfg, dep["id"], version=dep["version"], server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                self.assertEqual(rb["action"], "rollback")
                self.assertEqual(rb["release_id"], _REL_1)
                self.assertEqual(len(state.rollback_calls), 1)

                with self.assertRaises(ConflictError) as ctx:
                    hub_dom.hub_deployment_rollback(
                        cfg, dep["id"], version=999, server=url, token=_USER_TOKEN, apply=True
                    )
                self.assertEqual(ctx.exception.code, "HUB_VERSION_CONFLICT")

                # A queued deployment cannot be rolled back.
                state.create_state = "queued"
                queued = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                with self.assertRaises(ConflictError) as ctx2:
                    hub_dom.hub_deployment_rollback(
                        cfg, queued["id"], server=url, token=_USER_TOKEN, apply=True
                    )
                self.assertEqual(ctx2.exception.code, "HUB_INVALID_STATE")
        finally:
            _shutdown(srv)

    def test_cancel_preview_apply_idempotency_and_stale_cas(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                dep = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]

                preview = hub_dom.hub_deployment_cancel(
                    cfg, dep["id"], server=url, token=_USER_TOKEN, apply=False
                )
                self.assertFalse(preview.data["applied"])
                self.assertEqual(state.cancel_calls, [])

                canceled = hub_dom.hub_deployment_cancel(
                    cfg, dep["id"], server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                self.assertEqual(canceled["state"], "canceled")
                self.assertEqual(canceled["version"], 2)

                # Repeated cancel is idempotent.
                again = hub_dom.hub_deployment_cancel(
                    cfg, dep["id"], server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                self.assertEqual(again["state"], "canceled")
                self.assertEqual(again["version"], 2)

                with self.assertRaises(ConflictError) as ctx:
                    hub_dom.hub_deployment_cancel(
                        cfg, dep["id"], version=1, server=url, token=_USER_TOKEN, apply=True
                    )
                self.assertEqual(ctx.exception.code, "HUB_VERSION_CONFLICT")

                # A succeeded deployment cannot be canceled.
                state.create_state = "succeeded"
                done = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN, apply=True
                ).data["deployment"]
                with self.assertRaises(ConflictError) as ctx2:
                    hub_dom.hub_deployment_cancel(
                        cfg, done["id"], server=url, token=_USER_TOKEN, apply=True
                    )
                self.assertEqual(ctx2.exception.code, "HUB_INVALID_STATE")
        finally:
            _shutdown(srv)

    def test_deployment_wait_timeout_is_reported_as_check_failure(self) -> None:
        srv, state, url = _start_deployment_stub()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = self._cfg(Path(td))
                state.create_state = "running"  # never reaches a terminal state
                res = hub_dom.hub_release_deploy(
                    cfg, _ENV_ID, release_id=_REL_1, server=url, token=_USER_TOKEN,
                    apply=True, wait=True, poll_seconds=0.05, timeout_seconds=0.2,
                )
                self.assertTrue(res.data["applied"])
                self.assertTrue(res.data["timed_out"])
                self.assertEqual(res.data["deployment"]["state"], "running")
                self.assertEqual(res.returncode, 1)
                self.assertEqual(res.phase, "check")
                self.assertIsNotNone(res.error)
        finally:
            _shutdown(srv)


if __name__ == "__main__":
    unittest.main()
