"""Reverse SSH WebSocket relay integration tests."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vision_cli import ssh_relay

SERVER_SCRIPT = Path(r"D:\hub\tools\hub_relay.py")


class _RelayTestHub:
    def __init__(self) -> None:
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                outer.requests.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Runner-Device-Id")))
                if self.path == "/api/v1/runner/me":
                    if self.headers.get("Authorization") != "Bearer runner-token" or self.headers.get("X-Runner-Device-Id") != "device-1":
                        self._json(401, {"error": {"code": "UNAUTHENTICATED"}})
                        return
                    self._json(200, {"id": "runner-1", "name": "test-runner", "platform": "windows-x64",
                                     "labels": {"station": "A"}, "device_id": "device-1", "status": "ready"})
                    return
                if self.path == "/api/v1/me":
                    if self.headers.get("Authorization") != "Bearer user-token":
                        self._json(401, {"error": {"code": "UNAUTHENTICATED"}})
                        return
                    self._json(200, {"id": "user-1", "username": "test"})
                    return
                if self.path == "/api/v1/environments/env-1":
                    self._json(200, {"id": "env-1", "target_platform": "windows-x64",
                                     "target_labels": {"station": "A"}})
                    return
                self._json(404, {"error": {"code": "NOT_FOUND"}})

            def _json(self, status, obj):
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _echo_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            def handle(c=conn):
                try:
                    while True:
                        data = c.recv(4096)
                        if not data:
                            break
                        c.sendall(b"echo:" + data)
                finally:
                    c.close()
            threading.Thread(target=handle, daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return port, srv, stop


@unittest.skipUnless(SERVER_SCRIPT.is_file(), "requires D:/hub/tools/hub_relay.py")
class SshRelayTests(unittest.TestCase):
    def test_runner_tunnel_and_session_roundtrip(self) -> None:
        hub = _RelayTestHub()
        relay_port = _free_port()
        env = dict(os.environ, HUB_API=hub.url, HUB_RELAY_HOST="127.0.0.1", HUB_RELAY_PORT=str(relay_port))
        proc = subprocess.Popen([sys.executable, str(SERVER_SCRIPT)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        echo_port, echo_srv, echo_stop = _echo_server()
        relay_base = f"http://127.0.0.1:{relay_port}"
        tunnel = ssh_relay.RelayTunnel(relay_base, "runner-token", "device-1", local_port=echo_port)
        bridge = None
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", relay_port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            tunnel.start()
            status = {}
            while time.monotonic() < deadline:
                status = ssh_relay.relay_status(relay_base, "user-token", "env-1")
                if status.get("available"):
                    break
                time.sleep(0.1)
            self.assertTrue(status.get("available"), status)
            self.assertEqual(status["runner_id"], "runner-1")
            with self.assertRaises(ssh_relay.RelayUnavailable):
                ssh_relay.relay_status(relay_base, "wrong", "env-1")
            bridge = ssh_relay.SessionBridge(relay_base, "user-token", "env-1")
            local_port = bridge.start()
            with socket.create_connection(("127.0.0.1", local_port), timeout=3) as client:
                client.sendall(b"hello")
                received = b""
                deadline = time.monotonic() + 5
                while len(received) < len(b"echo:hello") and time.monotonic() < deadline:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    received += chunk
            self.assertEqual(received, b"echo:hello")
        finally:
            if bridge is not None:
                bridge.close()
            tunnel.stop()
            echo_stop.set()
            try:
                echo_srv.close()
            except OSError:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            hub.server.shutdown()
            hub.server.server_close()


if __name__ == "__main__":
    unittest.main()
