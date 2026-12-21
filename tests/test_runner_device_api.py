"""Contract tests for Hub device-bound Runner activation, sync and reporting."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import hub_runner as hr
from vision_cli.config import RuntimeConfig
from vision_cli.hub_client import HubClient

RUNNER_ID = "11111111-1111-4111-8111-111111111111"
DEVICE_ID = "22222222-2222-4222-8222-222222222222"


class _ApiState:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict, dict]] = []
        self.report_payload: dict | None = None
        self.claim_calls = 0
        self.config_status = "ready"
        self.activation_calls = 0
        self.device_id = DEVICE_ID
        self.reported = threading.Event()

    def runner(self) -> dict:
        return {
            "id": RUNNER_ID, "name": "IPC-TEST-001", "status": self.config_status,
            "platform": "windows-x64", "labels": {"station": "IPC-TEST-001"},
            "max_concurrency": 1, "version": 1, "config_version": 2,
            "device_id": self.device_id, "client_version": "AutoVision Edge V7 7.0.0",
            "report": self.report_payload or {}, "activated_at": "2026-12-18T06:00:00Z",
            "last_report_at": "2026-12-18T06:01:00Z", "last_seen_at": "2026-12-18T06:01:00Z",
            "created_at": "2026-12-18T05:59:00Z",
        }


def _start_api(state: _ApiState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _send(self, status: int, payload: dict | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _record(self, body: dict | None = None) -> None:
            state.requests.append((self.command, self.path, dict(self.headers), body or {}))

        def do_GET(self):
            self._record()
            if self.path == f"/api/v1/runners/{RUNNER_ID}":
                assert self.headers.get("Authorization") == "Bearer user-token"
                self._send(200, state.runner())
                return
            if self.path == "/api/v1/runner/me":
                assert self.headers.get("Authorization") == "Bearer hub_runner_device"
                assert self.headers.get("X-Runner-Device-Id") == state.device_id
                self._send(200, state.runner())
                return
            if self.path == "/api/v1/runner/config":
                assert self.headers.get("X-Runner-Device-Id") == state.device_id
                self._send(200, {
                    "runner_id": RUNNER_ID, "config_version": 2, "status": state.config_status,
                    "platform": "windows-x64", "labels": {"station": "IPC-TEST-001"},
                    "max_concurrency": 1, "poll_seconds": 1, "report_interval_seconds": 5,
                })
                return
            if self.path == "/api/v1/runner/ssh-ca":
                assert self.headers.get("X-Runner-Device-Id") == state.device_id
                self._send(200, {
                    "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey",
                    "fingerprint": "SHA256:testfingerprint",
                    "created_at": "2026-12-18T05:00:00Z",
                })
                return
            self._send(404, {"error": {"code": "NOT_FOUND", "message": "missing", "details": {}}})

        def do_PATCH(self):
            body = self._body()
            self._record(body)
            if self.path == f"/api/v1/runners/{RUNNER_ID}":
                assert self.headers.get("Authorization") == "Bearer user-token"
                assert self.headers.get("If-Match") == '"v1"'
                updated = {**state.runner(), **body, "version": 2, "config_version": 3}
                state.updated_runner = updated
                self._send(200, updated)
                return
            self._send(404, {"error": {"code": "NOT_FOUND", "message": "missing", "details": {}}})

        def do_DELETE(self):
            self._record()
            if self.path == f"/api/v1/runners/{RUNNER_ID}/permanent":
                assert self.headers.get("Authorization") == "Bearer user-token"
                self._send(204)
                return
            self._send(404, {"error": {"code": "NOT_FOUND", "message": "missing", "details": {}}})

        def do_POST(self):
            body = self._body()
            self._record(body)
            if self.path == "/api/v1/runner/activate":
                state.activation_calls += 1
                assert "Authorization" not in self.headers
                assert body["activation_code"] == "hub_activate_" + "a" * 64
                assert len(body["device_id"]) == 36
                state.device_id = body["device_id"]
                self._send(201, {**state.runner(), "access_token": "hub_runner_device", "token_type": "Bearer"})
                return
            if self.path == f"/api/v1/runners/{RUNNER_ID}/restore":
                assert self.headers.get("Authorization") == "Bearer user-token"
                assert self.headers.get("If-Match") == '"v1"'
                self._send(200, {**state.runner(), "status": "ready", "version": 2})
                return
            if self.path == f"/api/v1/runners/{RUNNER_ID}/activation":
                assert self.headers.get("Authorization") == "Bearer user-token"
                assert self.headers.get("If-Match") == '"v1"'
                assert body == {"expires_in_seconds": 60}
                self._send(201, {**state.runner(), "activation_code": "hub_activate_" + "a" * 64,
                                 "expires_at": "2026-12-18T06:15:00Z"})
                return
            if self.path == "/api/v1/runner/report":
                assert self.headers.get("X-Runner-Device-Id") == state.device_id
                state.report_payload = body
                state.reported.set()
                self._send(200, {**state.runner(), "report": body})
                return
            if self.path == "/api/v1/runner/claim":
                assert self.headers.get("X-Runner-Device-Id") == state.device_id
                state.claim_calls += 1
                self._send(204)
                return
            self._send(404, {"error": {"code": "NOT_FOUND", "message": "missing", "details": {}}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class RunnerDeviceApiTests(unittest.TestCase):
    def test_device_api_activation_config_report_and_ssh_ca(self) -> None:
        state = _ApiState()
        server = _start_api(state)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin = HubClient(url, token="user-token")
            act = admin.create_runner_activation(RUNNER_ID, expires_in_seconds=60)
            self.assertTrue(act["activation_code"].startswith("hub_activate_"))
            activated = HubClient(url).activate_runner(act["activation_code"], device_id=DEVICE_ID)
            self.assertEqual(activated["access_token"], "hub_runner_device")
            device = HubClient(url, token=activated["access_token"], runner_device_id=DEVICE_ID)
            self.assertEqual(device.get_runner_me()["name"], "IPC-TEST-001")
            self.assertEqual(device.get_runner_config()["poll_seconds"], 1)
            updated = device.report_runner(
                client_version="AutoVision Edge V7 7.0.0", hostname="HOST-1",
                environment={"mvp_installed": False}, projects=[{"name": "Demo"}],
            )
            self.assertEqual(updated["report"]["hostname"], "HOST-1")
            self.assertEqual(device.get_runner_ssh_ca()["fingerprint"], "SHA256:testfingerprint")
            self.assertIsNone(device.claim_job())
            self.assertEqual(state.report_payload["environment"], {"mvp_installed": False})
            self.assertTrue(all(
                headers.get("X-Runner-Device-Id") == DEVICE_ID
                for method, path, headers, _body in state.requests
                if path.startswith("/api/v1/runner/") and path not in (
                    "/api/v1/runner/activate",)
            ))
        finally:
            server.shutdown()
            server.server_close()

    def test_bridge_activation_persists_identity_and_fetches_ssh_ca(self) -> None:
        from client.bridge import IPCBridgeState

        state = _ApiState()
        server = _start_api(state)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "VISION_STATE_DIR": tmp, "NO_PROXY": "127.0.0.1,localhost",
            }):
                bridge = IPCBridgeState(Path(tmp))
                result = bridge.activate_runner(
                    hub_server=url, activation_code="hub_activate_" + "a" * 64,
                )
                self.assertEqual(result["runner"]["name"], "IPC-TEST-001")
                self.assertEqual(bridge.line_name, "IPC-TEST-001")
                saved = json.loads((Path(tmp) / "ipc_client.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["runner_token"], "hub_runner_device")
                self.assertEqual(saved["runner_device_id"], bridge.runner_device_id)
                self.assertEqual(saved["runner_identity"]["name"], "IPC-TEST-001")
                self.assertNotIn("hub_runner_device", json.dumps(bridge.locked_context()))
                ca = bridge.fetch_hub_ssh_ca()
                self.assertTrue(ca["ok"])
                self.assertEqual(ca["fingerprint"], "SHA256:testfingerprint")
        finally:
            server.shutdown()
            server.server_close()

    def test_runner_update_restore_and_permanent_delete_api(self) -> None:
        state = _ApiState()
        server = _start_api(state)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            client = HubClient(url, token="user-token")
            updated = client.update_runner(
                RUNNER_ID, version=1, name="IPC-TEST-002", platform="windows-x64",
                labels={"line": "line-2", "node": "IPC-TEST-002"}, max_concurrency=2,
                status="draining",
            )
            self.assertEqual(updated["labels"], {"line": "line-2", "node": "IPC-TEST-002"})
            self.assertEqual(updated["version"], 2)
            restored = client.restore_runner(RUNNER_ID, version=1)
            self.assertEqual(restored["status"], "ready")
            self.assertEqual(client.purge_runner(RUNNER_ID), {"status": 204})
            patch_calls = [r for r in state.requests if r[0] == "PATCH"]
            self.assertEqual(len(patch_calls), 1)
            self.assertEqual(patch_calls[0][2].get("If-Match"), '"v1"')
            self.assertEqual(patch_calls[0][3]["labels"], {"line": "line-2", "node": "IPC-TEST-002"})
        finally:
            server.shutdown()
            server.server_close()

    def test_runner_update_cli_preview_apply_and_local_config_refresh(self) -> None:
        from vision_cli.domains import hub as hub_dom
        state = _ApiState()
        server = _start_api(state)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            with tempfile.TemporaryDirectory() as tmp:
                cfg = RuntimeConfig.load(
                    bin_dir=Path(tmp) / "bin", project_dir=Path(tmp) / "Project",
                    state_dir=Path(tmp) / "state",
                )
                cfg.state_dir.mkdir(parents=True)
                hc_mod = __import__("vision_cli.hub_client", fromlist=["HubClient"])
                hc_mod.save_runner_settings(cfg, hc_mod.RunnerSettings(
                    server_url=url, runner_id=RUNNER_ID, name="IPC-TEST-001",
                    token="hub_runner_keep", platform="windows-x64",
                    labels={"station": "IPC-TEST-001"}, device_id=DEVICE_ID,
                ))
                client = HubClient(url, token="user-token")
                with patch("vision_cli.domains.hub._client_from_args", return_value=(client, object())):
                    preview = hub_dom.hub_runner_update(
                        cfg, RUNNER_ID, labels=["station=line-2", "line=l1"],
                        max_concurrency=2, apply=False,
                    )
                    self.assertFalse(preview.data["applied"])
                    self.assertEqual(preview.data["patch"]["labels"], {"station": "line-2", "line": "l1"})
                    self.assertEqual(len([r for r in state.requests if r[0] == "PATCH"]), 0)
                    applied = hub_dom.hub_runner_update(
                        cfg, RUNNER_ID, labels=["station=line-2", "line=l1"],
                        max_concurrency=2, apply=True,
                    )
                    self.assertTrue(applied.data["applied"])
                    self.assertTrue(applied.data["local_runner_config_updated"])
                    saved = hc_mod.load_runner_settings(cfg)
                    self.assertEqual(saved.labels, {"station": "line-2", "line": "l1"})
                    self.assertEqual(saved.token, "hub_runner_keep")
                    delete_refused = hub_dom.hub_runner_delete(cfg, RUNNER_ID, apply=False)
                    self.assertTrue(delete_refused.data["requires_disabled"])
                    with self.assertRaisesRegex(Exception, "disabled"):
                        hub_dom.hub_runner_delete(cfg, RUNNER_ID, apply=True)
                    client.purge_runner(RUNNER_ID)
        finally:
            server.shutdown()
            server.server_close()

    def test_loop_syncs_config_reports_and_honors_draining(self) -> None:
        state = _ApiState()
        state.config_status = "draining"
        server = _start_api(state)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            with tempfile.TemporaryDirectory() as tmp:
                cfg = RuntimeConfig.load(
                    bin_dir=Path(tmp), project_dir=Path(tmp) / "Project",
                    state_dir=Path(tmp) / "state",
                )
                cfg.project_dir.mkdir(parents=True)
                (cfg.project_dir / "Demo.xml").write_text("<Project/>", encoding="utf-8")
                stop = threading.Event()
                events: list[dict] = []

                def on_state(info: dict) -> None:
                    events.append(info)
                    if info.get("config", {}).get("status") == "draining":
                        threading.Timer(0.05, stop.set).start()

                result = hr.run_loop(
                    cfg, server=url, runner_token="hub_runner_device",
                    runner_device_id=DEVICE_ID, stop_event=stop, poll_seconds=0.01,
                    on_state=on_state,
                )
                self.assertEqual(result["mode"], "loop")
                self.assertEqual(state.claim_calls, 0)
                self.assertTrue(any(item.get("config", {}).get("status") == "draining" for item in events))
                self.assertTrue(any(item.get("runner", {}).get("status") == "draining" for item in events))
                self.assertEqual(state.report_payload["client_version"], f"vcli {hr.__version__}")
                self.assertEqual(state.report_payload["projects"], [{"name": "Demo", "size": 10}])
                self.assertFalse(state.report_payload["environment"]["mvp_installed"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
