"""Tests for the standalone Tune Lab SSE client (no Tk window required)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "tune_lab_sse", ROOT / "tools" / "tune_lab_sse.py"
)
assert SPEC and SPEC.loader
tool = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = tool
SPEC.loader.exec_module(tool)


def _write_meta(state_dir: str | Path, **overrides) -> dict:
    daemon_dir = Path(state_dir) / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "pid": 1234,
        "host": "127.0.0.1",
        "port": 62688,
        "token": "secret-token",
    }
    data.update(overrides)
    (daemon_dir / "vcli_daemon.json").write_text(json.dumps(data), encoding="utf-8")
    return data


def _run_capture(args: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = tool.main(args)
    return rc, buf.getvalue()


def _header(request: dict, name: str) -> str | None:
    """Case-insensitive header lookup (urllib normalizes Header-Case)."""
    for key, value in request.get("headers", {}).items():
        if key.lower() == name.lower():
            return value
    return None


class _RecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - silence test server
        return

    def _write_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, method: str, payload=None) -> None:
        self.server.requests.append(
            {
                "method": method,
                "path": self.path,
                "headers": dict(self.headers),
                "payload": payload,
            }
        )

    def do_GET(self) -> None:  # noqa: N802
        self._record("GET")
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/v1/events":
            body = str(self.server.sse_body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/v1/status":
            self._write_json(200, self.server.status_payload)
            return
        self._write_json(404, {"ok": False, "error": "unknown endpoint"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            payload = None
        self._record("POST", payload)
        if self.server.control_status != 200:
            self._write_json(
                self.server.control_status,
                {"ok": False, "error": "control unsupported"},
            )
            return
        action = payload.get("action") if isinstance(payload, dict) else None
        self._write_json(200, {"ok": True, "action": action})


class _LocalDaemonTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        self.server.requests = []
        self.server.sse_body = ""
        self.server.status_payload = {}
        self.server.control_status = 200
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        def _stop() -> None:
            self.server.shutdown()
            self.thread.join(timeout=2.0)
            self.server.server_close()

        self.addCleanup(_stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"


class MetadataTests(unittest.TestCase):
    def test_load_daemon_meta_valid_missing_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(tool.load_daemon_meta(tmp))
            meta = _write_meta(tmp)
            loaded = tool.load_daemon_meta(tmp)
            self.assertEqual(loaded, meta)

            path = Path(tmp) / "daemon" / "vcli_daemon.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(tool.load_daemon_meta(tmp))

            path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
            self.assertIsNone(tool.load_daemon_meta(tmp))

    def test_resolve_connection_from_metadata_and_explicit_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_meta(tmp, host="127.0.0.1", port=12345, token="meta-token")
            conn = tool.resolve_connection(tmp)
            self.assertEqual(conn.base, "http://127.0.0.1:12345")
            self.assertEqual(conn.token, "meta-token")
            self.assertTrue(conn.state_dir.is_absolute())

            explicit = tool.resolve_connection(tmp, base="127.0.0.1:9999/", token="cli-token")
            self.assertEqual(explicit.base, "http://127.0.0.1:9999")
            self.assertEqual(explicit.token, "cli-token")

    def test_resolve_connection_reports_missing_metadata_or_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(tool.TuneLabError):
                tool.resolve_connection(tmp)
            _write_meta(tmp, token="")
            with self.assertRaises(tool.TuneLabError):
                tool.resolve_connection(tmp)


class UrlTests(unittest.TestCase):
    def test_sse_url_without_and_with_token(self) -> None:
        plain = tool.sse_url("http://127.0.0.1:9/", "req-1")
        self.assertEqual(plain, "http://127.0.0.1:9/v1/events?request_id=req-1")

        with_token = urllib.parse.urlsplit(
            tool.sse_url("http://127.0.0.1:9", "req-2", token="tok en", after_seq=7)
        )
        self.assertEqual(with_token.path, "/v1/events")
        query = urllib.parse.parse_qs(with_token.query)
        self.assertEqual(query["request_id"], ["req-2"])
        self.assertEqual(query["token"], ["tok en"])
        self.assertEqual(query["after_seq"], ["7"])

    def test_url_normalization_and_redaction(self) -> None:
        self.assertEqual(tool.normalize_base("127.0.0.1:62688/"), "http://127.0.0.1:62688")
        self.assertEqual(tool.control_url("127.0.0.1:62688/"), "http://127.0.0.1:62688/v1/control")
        self.assertEqual(tool.status_url("http://x:1/"), "http://x:1/v1/status")
        redacted = tool.redact_token("http://x:1/v1/events?request_id=a&token=s3cret")
        self.assertIn("token=***", redacted)
        self.assertNotIn("s3cret", redacted)

    def test_validate_request_id(self) -> None:
        self.assertEqual(tool.validate_request_id("abc-123_X"), "abc-123_X")
        for bad in ("", "  ", "../x", "a/b", "a.b", "x" * 65):
            with self.assertRaises(ValueError):
                tool.validate_request_id(bad)


class SseParserTests(unittest.TestCase):
    def test_parse_sse_line_comments_data_and_fields(self) -> None:
        self.assertEqual(tool.parse_sse_line(": ping"), ("comment", "ping"))
        self.assertEqual(tool.parse_sse_line("data: {\"a\": 1}\r\n"), ("data", '{"a": 1}'))
        self.assertEqual(tool.parse_sse_line("event: progress\n"), ("event", "progress"))
        self.assertEqual(tool.parse_sse_line("retry\n"), ("retry", ""))
        self.assertEqual(tool.parse_sse_line("\n"), ("", ""))

    def test_data_frames_heartbeat_and_multiline_data(self) -> None:
        chunks = [
            b": ping\n\n",
            b'data: {"request_id": "r1", "seq": 1, "event": "start", "data": {}}\n\n',
            b": another heartbeat\n\n",
            b'data: {"request_id": "r1",\n',
            b'data:  "seq": 2, "event": "progress", "data": {"line": "hello"}}\n\n',
            b'data: {"request_id": "r1", "seq": 3, "event": "done", "data": {"ok": true}}\n\n',
        ]
        events = list(tool.parse_sse_stream(chunks))
        self.assertEqual([event["event"] for event in events], ["start", "progress", "done"])
        self.assertEqual(events[1]["seq"], 2)
        self.assertEqual(events[1]["data"], {"line": "hello"})
        self.assertTrue(events[2]["data"]["ok"])

    def test_partial_lines_are_buffered_and_incomplete_event_discarded(self) -> None:
        parser = tool.SseParser()
        self.assertEqual(parser.feed('data: {"event": "pro'), [])
        self.assertEqual(parser.feed('gress"}\n'), [])
        self.assertEqual(parser.feed("\n"), [{"event": "progress"}])

        self.assertEqual(parser.feed('data: {"event": "start"}\n'), [])
        # EOF without a blank line: the event is incomplete and must not fire.
        self.assertEqual(parser.close(), [])

    def test_invalid_json_and_non_object_frames_are_ignored(self) -> None:
        events = list(
            tool.parse_sse_stream(
                [
                    "data: not-json\n\n",
                    "data: [1, 2, 3]\n\n",
                    'data: {"event": "log", "data": {"line": "ok"}}\n\n',
                ]
            )
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "log")

    def test_parse_sse_stream_handles_crlf(self) -> None:
        events = list(tool.parse_sse_stream(['data: {"event": "done"}\r\n\r\n']))
        self.assertEqual(events, [{"event": "done"}])


class HttpIntegrationTests(_LocalDaemonTestCase):
    def test_iter_sse_events_reads_stream_with_header(self) -> None:
        self.server.sse_body = (
            ": ping\n\n"
            'data: {"request_id": "req-1", "seq": 1, "event": "start", "data": {}}\n\n'
            'data: {"request_id": "req-1", "seq": 2, "event": "progress", '
            '"data": {"line": "candidate 1/2"}}\n\n'
            'data: {"request_id": "req-1", "seq": 3, "event": "done", "data": {"ok": true}}\n\n'
        )
        url = tool.sse_url(self.base, "req-1")
        events = list(tool.iter_sse_events(url, token="secret-token", timeout=5.0))
        self.assertEqual([event["event"] for event in events], ["start", "progress", "done"])

        request = self.server.requests[-1]
        self.assertEqual(request["method"], "GET")
        self.assertTrue(request["path"].startswith("/v1/events?"))
        self.assertEqual(_header(request, "X-VCLI-Token"), "secret-token")

    def test_post_control_payload_and_headers(self) -> None:
        response = tool.post_control(
            self.base, "req-1", "pause", "secret-token", timeout=5.0
        )
        self.assertEqual(response, {"ok": True, "action": "pause"})
        request = self.server.requests[-1]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/v1/control")
        self.assertEqual(
            request["payload"], {"request_id": "req-1", "action": "pause"}
        )
        self.assertEqual(_header(request, "X-VCLI-Token"), "secret-token")
        self.assertIn("application/json", _header(request, "Content-Type") or "")

    def test_control_404_is_reported_as_unsupported(self) -> None:
        self.server.control_status = 404
        with self.assertRaises(tool.ControlUnsupported):
            tool.post_control(self.base, "req-1", "cancel", "tok", timeout=5.0)

    def test_control_500_is_a_request_error(self) -> None:
        self.server.control_status = 500
        with self.assertRaises(tool.ControlRequestError):
            tool.post_control(self.base, "req-1", "resume", "tok", timeout=5.0)

    def test_invalid_action_never_reaches_network(self) -> None:
        with self.assertRaises(ValueError):
            tool.post_control(self.base, "req-1", "explode", "tok", timeout=5.0)
        self.assertEqual(self.server.requests, [])

    def test_build_control_payload_validation(self) -> None:
        self.assertEqual(
            tool.build_control_payload("req-1", "PAUSE"),
            {"request_id": "req-1", "action": "pause"},
        )
        with self.assertRaises(ValueError):
            tool.build_control_payload("req-1", "stop")
        with self.assertRaises(ValueError):
            tool.build_control_payload("../bad", "pause")


class HeadlessAndListTests(_LocalDaemonTestCase):
    def test_headless_check_discovers_metadata_and_redacts_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_meta(tmp, port=23456, token="secret-token")
            rc, out = _run_capture(
                [
                    "--state-dir",
                    tmp,
                    "--request-id",
                    "req-abc",
                    "--headless-check",
                ]
            )
        self.assertEqual(rc, 0, out)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertEqual(report["base"], "http://127.0.0.1:23456")
        self.assertTrue(report["token_present"])
        self.assertEqual(report["request_id"], "req-abc")
        self.assertFalse(report["request_id_placeholder"])
        self.assertEqual(report["control_url"], "http://127.0.0.1:23456/v1/control")
        self.assertIn("request_id=req-abc", report["sse_url"])
        self.assertIn("after_seq=0", report["sse_url"])
        self.assertIn("token=***", report["sse_url"])
        self.assertNotIn("secret-token", out)
        self.assertEqual(report["daemon_meta"]["found"], True)
        self.assertNotIn("token", report["daemon_meta"])

    def test_headless_check_without_request_id_uses_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_meta(tmp)
            rc, out = _run_capture(["--state-dir", tmp, "--headless-check"])
        self.assertEqual(rc, 0, out)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["request_id_placeholder"])
        self.assertIn("%3Crequest-id%3E", report["sse_url"])

    def test_headless_check_with_explicit_base_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = _run_capture(
                [
                    "--state-dir",
                    tmp,
                    "--base",
                    "127.0.0.1:7777/",
                    "--token",
                    "cli-token",
                    "--request-id",
                    "req-1",
                    "--headless-check",
                ]
            )
        self.assertEqual(rc, 0, out)
        report = json.loads(out)
        self.assertEqual(report["base"], "http://127.0.0.1:7777")
        self.assertEqual(report["daemon_meta"], {"found": False})
        self.assertNotIn("cli-token", out)

    def test_headless_check_without_daemon_returns_error_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = _run_capture(["--state-dir", tmp, "--headless-check"])
        self.assertEqual(rc, 1)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertTrue(report["problems"])

    def test_list_prints_active_requests_and_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            port = int(self.server.server_address[1])
            _write_meta(tmp, port=port)
            self.server.status_payload = {
                "ok": True,
                "event_stream": True,
                "event_stream_version": 1,
                "active_requests": ["req-a", "req-b"],
            }
            rc, out = _run_capture(["--state-dir", tmp, "--list"])
        self.assertEqual(rc, 0, out)
        report = json.loads(out)
        self.assertTrue(report["ok"])
        self.assertTrue(report["event_stream"])
        self.assertEqual(report["event_stream_version"], 1)
        self.assertEqual(report["active_requests"], ["req-a", "req-b"])
        self.assertTrue(report["active_requests_supported"])

    def test_list_degrades_on_old_daemon_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            port = int(self.server.server_address[1])
            _write_meta(tmp, port=port)
            self.server.status_payload = {"ok": True}
            rc, out = _run_capture(["--state-dir", tmp, "--list"])
        self.assertEqual(rc, 0, out)
        report = json.loads(out)
        self.assertFalse(report["event_stream"])
        self.assertIsNone(report["event_stream_version"])
        self.assertEqual(report["active_requests"], [])
        self.assertFalse(report["active_requests_supported"])


class FormatEventTests(unittest.TestCase):
    def test_progress_line_and_clock(self) -> None:
        line = tool.format_event(
            {
                "seq": 4,
                "event": "progress",
                "data": {"line": "candidate 2/8"},
                "ts": "2026-12-09T10:00:00.123+00:00",
            }
        )
        self.assertIn("#4", line)
        self.assertIn("progress", line)
        self.assertIn("candidate 2/8", line)
        self.assertNotIn("{", line)

    def test_metric_is_json(self) -> None:
        line = tool.format_event({"seq": 1, "event": "metric", "data": {"z": 1, "a": 2}})
        self.assertIn('"a": 2', line)
        self.assertIn('"z": 1', line)


if __name__ == "__main__":
    unittest.main()
