"""Daemon persistent job API: submit/list/get/SSE/control and restart durability."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from vision_cli import progress_channel, tuning_live
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import VcliDaemonServer
from vision_cli.envelope import CommandResult
from vision_cli.job_store import JobStore

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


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
        timeout: float = 10.0,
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
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"error": raw}
            return exc.code, parsed

    def _request_with_headers(
        self,
        method: str,
        path: str,
        *,
        if_none_match: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict, dict]:
        headers = {"X-VCLI-Token": self.server.token}
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}{path}",
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, dict(exc.headers), json.loads(raw) if raw else {}

    def _sse(self, path: str, *, token: str | None = None, timeout: float = 15.0):
        headers = {}
        if token:
            headers["X-VCLI-Token"] = token
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.server.port}{path}", headers=headers
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def _wait_terminal(self, job_id: str, *, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict | None = None
        while time.monotonic() < deadline:
            status, body = self._request("GET", f"/v1/jobs/{job_id}")
            if status == 200:
                last = body["job"]
                if last.get("status") in TERMINAL:
                    return last
            time.sleep(0.02)
        self.fail(f"job {job_id} did not reach a terminal state: {last}")


class _ServerBase(_ServerHttpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)
        self.server = VcliDaemonServer(self.cfg, port=0, write_state_file=False)
        self.server.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self._tmp.cleanup()


class SubmitListGetTests(_ServerBase):
    def test_flow_job_cancel_propagates_to_flow_steps(self) -> None:
        spec = {
            "steps": [
                {
                    "id": "loop",
                    "repeat": 200,
                    "steps": [{"id": "tick", "sleep_ms": 50}],
                }
            ]
        }
        status, body = self._request(
            "POST",
            "/v1/jobs",
            {
                "argv": [
                    "--state-dir", str(self.cfg.state_dir),
                    "flow", "run", "--spec-json", json.dumps(spec),
                ],
            },
        )
        self.assertEqual(status, 200, body)
        job_id = body["job_id"]

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status, detail = self._request("GET", f"/v1/jobs/{job_id}")
            if status == 200 and detail["job"]["status"] == "running":
                break
            time.sleep(0.02)
        else:
            self.fail("flow job never reached running")

        status, control = self._request(
            "POST", f"/v1/jobs/{job_id}/control", {"action": "cancel"}
        )
        self.assertEqual(status, 200, control)

        job = self._wait_terminal(job_id, timeout=10.0)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["result"]["returncode"], 130)
        self.assertEqual(job["result"]["phase"], "cancelled")

    def test_submit_list_get_and_stream_events(self) -> None:
        status, body = self._request(
            "POST",
            "/v1/jobs",
            {
                "argv": ["--state-dir", str(self.cfg.state_dir), "buffer", "projects"],
                "priority": 7,
                "resources": ["gpu:0"],
                "max_retries": 0,
            },
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "queued")
        job_id = body["job_id"]

        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["priority"], 7)
        self.assertEqual(job["resources"], ["gpu:0"])
        self.assertIsNotNone(job["result"])
        self.assertEqual(job["result"]["returncode"], 0)
        self.assertIsNone(job["lease"])

        status, listing = self._request("GET", "/v1/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(listing["count"], 1)
        self.assertEqual(listing["jobs"][0]["job_id"], job_id)

        status, detail = self._request("GET", f"/v1/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["job"]["job_id"], job_id)

        with self._sse(
            f"/v1/jobs/{job_id}/events", token=self.server.token
        ) as resp:
            events = _parse_sse(resp.read().decode("utf-8"))
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[0], "queued")
        self.assertIn("start", kinds)
        self.assertIn("result", kinds)
        self.assertEqual(kinds[-1], "done")
        self.assertEqual(events[-1]["data"]["status"], "succeeded")

        # after_seq is strictly-greater replay.
        with self._sse(
            f"/v1/jobs/{job_id}/events?after_seq=1", token=self.server.token
        ) as resp:
            tail = _parse_sse(resp.read().decode("utf-8"))
        self.assertTrue(tail)
        self.assertTrue(all(e["seq"] > 1 for e in tail))
        self.assertEqual(tail[-1]["event"], "done")

    def test_validation_auth_and_not_found(self) -> None:
        status, _ = self._request("POST", "/v1/jobs", {"argv": []}, token=False)
        self.assertEqual(status, 401)

        for bad in (
            {},
            {"argv": "not-a-list"},
            {"argv": [1, 2]},
            {"argv": ["x"], "resources": "host:a"},
            {"argv": ["x"], "priority": "high"},
            {"argv": ["x"], "max_retries": -1},
            {"argv": ["x"], "request_id": "../escape"},
        ):
            status, body = self._request("POST", "/v1/jobs", bad)
            self.assertEqual(status, 400, (bad, body))

        status, _ = self._request("GET", "/v1/jobs/x.y")
        self.assertEqual(status, 400)
        status, _ = self._request("GET", "/v1/jobs/never-seen")
        self.assertEqual(status, 404)
        status, _ = self._request(
            "GET", "/v1/jobs/never-seen/events", token=self.server.token
        )
        self.assertEqual(status, 404)
        status, _ = self._request(
            "POST", "/v1/jobs/never-seen/control", {"action": "pause"}
        )
        self.assertEqual(status, 404)

    def test_auth_failure_drains_body_and_keeps_connection_usable(self) -> None:
        # A rejected POST must consume its body before returning, otherwise
        # the next keep-alive request is misparsed (and on Windows the socket
        # reset can even discard the 401 response, WinError 10053).
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            body = json.dumps({"argv": []}).encode("utf-8")
            headers = {"Content-Type": "application/json; charset=utf-8"}
            conn.request("POST", "/v1/jobs", body=body, headers=headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 401)
            resp.read()

            conn.request(
                "POST",
                "/v1/jobs",
                body=body,
                headers={**headers, "X-VCLI-Token": self.server.token},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 400)
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(payload["ok"])
        finally:
            conn.close()

    def test_invalid_after_seq_and_action(self) -> None:
        status, body = self._request(
            "POST",
            "/v1/jobs",
            {"argv": ["--state-dir", str(self.cfg.state_dir), "buffer", "projects"]},
        )
        job_id = body["job_id"]
        self._wait_terminal(job_id)
        for raw in ("nope", "-1"):
            status, _ = self._request(
                "GET",
                f"/v1/jobs/{job_id}/events?after_seq={raw}",
                token=self.server.token,
            )
            self.assertEqual(status, 400)
        status, _ = self._request(
            "POST", f"/v1/jobs/{job_id}/control", {"action": "warp"}
        )
        self.assertEqual(status, 400)
        # Terminal job control is a conflict.
        status, _ = self._request(
            "POST", f"/v1/jobs/{job_id}/control", {"action": "pause"}
        )
        self.assertEqual(status, 409)


class JobBatchAndEtagTests(_ServerBase):
    def test_batch_since_returns_only_changed_jobs(self) -> None:
        # Hold the declared resource so both jobs stay queued: their versions
        # then change only via submit/control, making the cursor deterministic.
        self.server.jobs.leases.acquire("blocker", ["host:7"])
        try:
            status, first = self._request(
                "POST", "/v1/jobs", {"argv": ["first"], "resources": ["host:7"]}
            )
            self.assertEqual(status, 200, first)
            first_id = first["job_id"]

            status, listing = self._request("GET", "/v1/jobs?since=0")
            self.assertEqual(status, 200, listing)
            data = listing["data"]
            self.assertIn(first_id, [job["job_id"] for job in data["jobs"]])
            self.assertFalse(data["unchanged"])
            self.assertIn(data["next_poll_ms"], (50, 250, 500))
            cursor = data["version"]
            self.assertGreater(cursor, 0)

            # Same cursor, no mutation: stable version and no rows.
            status, again = self._request("GET", f"/v1/jobs?since={cursor}")
            self.assertEqual(status, 200)
            self.assertEqual(again["data"]["version"], cursor)
            self.assertEqual(again["data"]["jobs"], [])
            self.assertTrue(again["data"]["unchanged"])

            status, second = self._request(
                "POST", "/v1/jobs", {"argv": ["second"], "resources": ["host:7"]}
            )
            self.assertEqual(status, 200, second)
            second_id = second["job_id"]

            status, incremental = self._request(
                "GET", f"/v1/jobs?since={cursor}"
            )
            self.assertEqual(status, 200)
            self.assertFalse(incremental["data"]["unchanged"])
            self.assertGreater(incremental["data"]["version"], cursor)
            self.assertEqual(
                [job["job_id"] for job in incremental["data"]["jobs"]], [second_id]
            )

            # ids narrows the incremental diff; the unchanged first job is absent.
            status, narrowed = self._request(
                "GET", f"/v1/jobs?since={cursor}&ids={first_id}"
            )
            self.assertEqual(status, 200)
            self.assertEqual(narrowed["data"]["jobs"], [])

            # Legacy shape (no ids/since) is unchanged.
            status, legacy = self._request("GET", "/v1/jobs?status=queued")
            self.assertEqual(status, 200)
            self.assertEqual(legacy["count"], 2)
            self.assertNotIn("data", legacy)

            # A cursor from the future is stale and yields the full snapshot.
            status, stale = self._request(
                "GET", f"/v1/jobs?since={incremental['data']['version'] + 1000}"
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(stale["data"]["jobs"]), 2)
            self.assertFalse(stale["data"]["unchanged"])
        finally:
            self.server.jobs.leases.release("blocker")

    def test_invalid_batch_params_are_400(self) -> None:
        for path in (
            "/v1/jobs?since=nope",
            "/v1/jobs?since=-1",
            "/v1/jobs?ids=../escape",
            "/v1/jobs?ids=,",
        ):
            status, body = self._request("GET", path)
            self.assertEqual(status, 400, (path, body))

    def test_conditional_get_returns_304_when_unchanged(self) -> None:
        status, body = self._request(
            "POST",
            "/v1/jobs",
            {"argv": ["--state-dir", str(self.cfg.state_dir), "buffer", "projects"]},
        )
        self.assertEqual(status, 200, body)
        job_id = body["job_id"]
        self._wait_terminal(job_id)

        status, headers, detail = self._request_with_headers(
            "GET", f"/v1/jobs/{job_id}"
        )
        self.assertEqual(status, 200, detail)
        etag = headers.get("ETag")
        self.assertTrue(etag)
        self.assertEqual(detail["job"]["job_id"], job_id)

        # Matching validators (strong and weak) short-circuit to 304.
        for validator in (etag, f"W/{etag}", "*"):
            status, headers_304, _ = self._request_with_headers(
                "GET", f"/v1/jobs/{job_id}", if_none_match=validator
            )
            self.assertEqual(status, 304, validator)
            self.assertEqual(headers_304.get("ETag"), etag)

        # A non-matching validator returns the full representation.
        status, headers_200, detail_200 = self._request_with_headers(
            "GET", f"/v1/jobs/{job_id}", if_none_match='"stale-etag"'
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers_200.get("ETag"), etag)
        self.assertEqual(detail_200["job"]["job_id"], job_id)


class _FakeArgs:
    def __init__(self, cfg: RuntimeConfig, handler) -> None:
        self.op = "demo.block"
        self.bin_dir = str(cfg.bin_dir)
        self.project_dir = str(cfg.project_dir)
        self.state_dir = str(cfg.state_dir)
        self.handler = handler
        self.local = False
        self.via_daemon = False
        self.progress = False


class JobControlTests(_ServerBase):
    def test_pause_resume_cancel_propagates_to_thread_local_and_tuning(self) -> None:
        started = threading.Event()
        seen: dict[str, object] = {}

        def handler(_args):
            control = progress_channel.get_control_context()
            seen["control"] = control
            # This is exactly how tuning_live resolves its control object.
            seen["tune_control"] = tuning_live._resolve_control(None)
            started.set()
            while True:
                if control.pause_point(where="job-test"):
                    raise tuning_live.TuneCancelled("cancelled by daemon test")
                time.sleep(0.01)

        args = _FakeArgs(self.cfg, handler)

        class _Parser:
            def parse_args(self, _argv):
                return args

        with mock.patch("vision_cli.cli.build_parser", return_value=_Parser()):
            status, body = self._request(
                "POST", "/v1/jobs", {"argv": ["demo", "block"]}
            )
            self.assertEqual(status, 200, body)
            job_id = body["job_id"]
            self.assertTrue(started.wait(10.0), "job executor did not start")

            status, paused = self._request(
                "POST", f"/v1/jobs/{job_id}/control", {"action": "pause"}
            )
            self.assertEqual(status, 200, paused)
            self.assertEqual(paused["state"], "paused")
            control = seen["control"]
            self.assertIs(seen["tune_control"], control)
            self.assertFalse(control.resume_event.is_set())
            time.sleep(0.1)
            self.assertEqual(self._request("GET", f"/v1/jobs/{job_id}")[1]["job"]["status"], "paused")

            status, resumed = self._request(
                "POST", f"/v1/jobs/{job_id}/control", {"action": "resume"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(resumed["state"], "running")
            self.assertTrue(control.resume_event.is_set())

            status, cancelling = self._request(
                "POST", f"/v1/jobs/{job_id}/control", {"action": "cancel"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(cancelling["state"], "cancelling")
            self.assertTrue(control.is_cancelled())

            job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["result"]["returncode"], 130)
        events = self.server.job_store.read_events(job_id)
        self.assertEqual(events[-1]["event"], "done")
        states = [e["data"]["state"] for e in events if e["event"] == "state"]
        for expected in ("running", "paused", "resumed", "cancelling", "cancelled"):
            self.assertIn(expected, states)


class RestartDurabilityTests(unittest.TestCase):
    def _cfg(self, root: Path) -> RuntimeConfig:
        return _make_cfg(root)

    def test_jobs_and_events_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            first = VcliDaemonServer(cfg, port=0, write_state_file=False)
            first.start()
            try:
                status, body = _post(first, "/v1/jobs", {
                    "argv": ["--state-dir", str(cfg.state_dir), "buffer", "projects"]
                })
                self.assertEqual(status, 200, body)
                job_id = body["job_id"]
                job = _wait_terminal(first, job_id)
                self.assertEqual(job["status"], "succeeded")
                before = first.job_store.read_events(job_id)
            finally:
                first.shutdown()

            second = VcliDaemonServer(cfg, port=0, write_state_file=False)
            second.start()
            try:
                status, detail = _get(second, f"/v1/jobs/{job_id}")
                self.assertEqual(status, 200)
                self.assertEqual(detail["job"]["status"], "succeeded")
                status, listing = _get(second, "/v1/jobs")
                self.assertEqual(listing["count"], 1)
                after = second.job_store.read_events(job_id)
                self.assertEqual([e["seq"] for e in after], [e["seq"] for e in before])
                self.assertEqual(after[-1]["event"], "done")
            finally:
                second.shutdown()

    def test_running_job_becomes_interrupted_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            store = JobStore(cfg.state_dir)
            store.create(
                {
                    "job_id": "orphan",
                    "request_id": "orphan-req",
                    "argv": ["buffer", "projects"],
                    "status": "running",
                    "priority": 0,
                    "resources": ["host:demo"],
                    "created_at": "2026-12-09T00:00:00.000+00:00",
                    "started_at": "2026-12-09T00:00:01.000+00:00",
                    "finished_at": None,
                    "pid": 999999,
                    "lease": {"resources": ["host:demo"]},
                    "max_retries": 0,
                    "attempt": 1,
                    "attempts": [],
                    "result": None,
                }
            )
            store.append_event("orphan", "start", {"attempt": 1})

            server = VcliDaemonServer(cfg, port=0, write_state_file=False)
            server.start()
            try:
                status, detail = _get(server, "/v1/jobs/orphan")
                self.assertEqual(status, 200)
                self.assertEqual(detail["job"]["status"], "interrupted")
                self.assertEqual(detail["job"]["error_code"], "JOB_INTERRUPTED")
                events = server.job_store.read_events("orphan")
                self.assertEqual(events[-1]["event"], "done")
                self.assertEqual(events[-1]["data"]["status"], "interrupted")
                self.assertIn(
                    "interrupted",
                    [e["data"].get("state") for e in events if e["event"] == "state"],
                )
                self.assertEqual(
                    server.status_snapshot()["job_recovery"]["interrupted"], ["orphan"]
                )
            finally:
                server.shutdown()


# ---- helpers for restart tests (separate server instances) ----------------


def _http(server: VcliDaemonServer, method: str, path: str, payload: dict | None = None):
    headers = {"X-VCLI-Token": server.token}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{server.port}{path}",
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw else {}


def _post(server: VcliDaemonServer, path: str, payload: dict):
    return _http(server, "POST", path, payload)


def _get(server: VcliDaemonServer, path: str):
    return _http(server, "GET", path)


def _wait_terminal(server: VcliDaemonServer, job_id: str, *, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        status, body = _get(server, f"/v1/jobs/{job_id}")
        if status == 200:
            last = body["job"]
            if last.get("status") in TERMINAL:
                return last
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish: {last}")


if __name__ == "__main__":
    unittest.main()
