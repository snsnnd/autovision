"""Focused tests for HubClient keep-alive reuse and streaming transfers."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vision_cli.hub_client import HubClient


class _TransportState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ports: list[int] = []
        self.uploads: dict[str, bytes] = {}
        self.download_payload = b""
        self.download_id = "att-1"


def _start_server(payload: bytes):
    state = _TransportState()
    state.download_payload = payload
    download_sha = hashlib.sha256(payload).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # pragma: no cover
            return

        def _record(self) -> None:
            with state.lock:
                state.ports.append(int(self.client_address[1]))

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload_obj: dict) -> None:
            raw = json.dumps(payload_obj).encode("utf-8")
            self._send_bytes(status, "application/json", raw)

        def do_GET(self) -> None:
            self._record()
            if self.path == "/api/v1/ping":
                self._send_json(200, {"ok": True, "sha": download_sha})
                return
            if self.path == f"/api/v1/attachments/{state.download_id}/content":
                self._send_bytes(200, "application/octet-stream", state.download_payload)
                return
            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "missing"}})

        def do_POST(self) -> None:
            self._record()
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            if self.path.startswith("/api/v1/repositories/") and self.path.endswith("/attachments"):
                ctype = self.headers.get("Content-Type", "")
                raw_msg = (
                    f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
                )
                msg = BytesParser(policy=email_policy).parsebytes(raw_msg)
                file_bytes = b""
                display_name = ""
                for part in msg.iter_parts():
                    name = part.get_param("name", header="Content-Disposition")
                    if name == "display_name":
                        display_name = part.get_content().strip()
                    elif name == "file":
                        file_bytes = part.get_payload(decode=True)
                att_id = f"att-{len(state.uploads) + 2}"
                state.uploads[att_id] = file_bytes
                self._send_json(201, {
                    "id": att_id,
                    "display_name": display_name,
                    "size": len(file_bytes),
                    "sha256": hashlib.sha256(file_bytes).hexdigest(),
                })
                return
            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "missing"}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


class HubTransportPoolTests(unittest.TestCase):
    def test_keep_alive_reuses_connection_and_streams_download_upload(self):
        payload = (b"download-block-" * 100000)  # ~1.4 MiB
        server, state = _start_server(payload)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with HubClient(base, token="test-token", timeout=5) as client:
                first = client.request_json("GET", "/api/v1/ping")
                second = client.request_json("GET", "/api/v1/ping")
                self.assertEqual(first["ok"], True)
                self.assertEqual(second["ok"], True)
                self.assertEqual(2, len(state.ports))
                self.assertEqual(1, len(set(state.ports)))

                with tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "nested" / "downloaded.bin"
                    progress: list[int] = []
                    client.download_attachment_to_file(
                        state.download_id,
                        dest,
                        expected_sha256=hashlib.sha256(payload).hexdigest(),
                        progress=progress.append,
                    )
                    self.assertEqual(payload, dest.read_bytes())
                    self.assertEqual(len(payload), sum(progress))
                    self.assertEqual(1, len(set(state.ports)))

                    upload_path = Path(td) / "upload.bin"
                    upload_bytes = (b"upload-block-" * 120000)
                    upload_path.write_bytes(upload_bytes)
                    upload_progress: list[int] = []
                    uploaded = client.upload_attachment(
                        "repo-1",
                        upload_path,
                        display_name="runtime/packs/test.pack",
                        progress=upload_progress.append,
                    )
                    self.assertEqual(upload_bytes, state.uploads[uploaded["id"]])
                    self.assertEqual(len(upload_bytes), sum(upload_progress))
                    self.assertEqual(len(upload_bytes), uploaded["size"])
                    self.assertEqual(1, len(set(state.ports)))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
