"""Settings probe dedupe and hot Runner reload contract tests."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from client.bridge import IPCBridgeState, _discover_mvplatform_bins, start_bridge_server
from client.desktop_app import resolve_dist_dir


class SettingsReloadTests(unittest.TestCase):
    def test_bounded_discovery_finds_arbitrary_bin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "bin_V2646"
            (target / "Project").mkdir(parents=True)
            (target / "MVPlatform.exe").write_bytes(b"MZ")
            (target / "Project" / "Locator01.xml").write_text("<Project/>", encoding="utf-8")
            skipped = root / "Windows" / "bin"
            skipped.mkdir(parents=True)
            (skipped / "MVPlatform.exe").write_bytes(b"MZ")
            found = _discover_mvplatform_bins([root], deadline_seconds=5)
            self.assertEqual(found, [target])

    def test_probe_deduplicates_project_xml_and_companion_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = base / "mvp"
            project_dir = bin_dir / "Project"
            project_dir.mkdir(parents=True)
            (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
            (project_dir / "Locator01.xml").write_text("<Project/>", encoding="utf-8")
            (project_dir / "Locator01").mkdir()
            (project_dir / "Other").mkdir()
            with patch.dict(os.environ, {"VISION_STATE_DIR": str(base / "state")}):
                state = IPCBridgeState(resolve_dist_dir())
                probe = state.probe_paths(
                    bin_dir=str(bin_dir), project_dir=str(project_dir),
                    state_dir=str(base / "state"),
                )
            self.assertEqual(probe["detected_projects"], ["Locator01", "Other"])
            self.assertEqual(probe["suggested_project"], "Locator01")

    def test_runner_restarts_automatically_for_path_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VISION_STATE_DIR": tmp, "VISION_BIN_DIR": str(Path(tmp) / "old"),
        }):
            base = Path(tmp)
            old_bin = base / "old"
            new_bin = base / "new"
            old_bin.mkdir()
            new_bin.mkdir()
            state = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
            state.hub_server_override = "http://127.0.0.1:9"
            state.runner_token_override = "hub_runner_test"
            state.bin_dir = str(old_bin)
            state.project_dir = str(old_bin / "Project")
            state.state_dir = str(base)
            state.runner_autostart = True
            state.save_persisted_settings()

            calls: list[dict] = []

            def fake_run_loop(cfg, **kwargs):
                calls.append({
                    "bin_dir": str(cfg.bin_dir), "project_dir": str(cfg.project_dir),
                    "server": kwargs.get("server"), "token": kwargs.get("runner_token"),
                })
                stop = kwargs.get("stop_event")
                if stop is not None:
                    while not stop.is_set():
                        time.sleep(0.02)
                return {"mode": "loop"}

            with patch("vision_cli.hub_runner.run_loop", side_effect=fake_run_loop):
                server, reopened, port = start_bridge_server(resolve_dist_dir(), desktop_shell=True)
                try:
                    deadline = time.monotonic() + 3
                    while len(calls) < 1 and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(len(calls), 1)
                    payload = {
                        "line_name": "IPC-TEST-001",
                        "locked_project": "Locator01",
                        "bin_dir": str(new_bin),
                        "project_dir": str(new_bin / "Project"),
                        "state_dir": str(base),
                        "daemon_port": 18790,
                        "hub_server": "http://127.0.0.1:9",
                    }
                    request = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/ipc/settings/save",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(request, timeout=8) as response:
                        result = json.load(response)
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(result["data"]["runner_restarted"])
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1]["bin_dir"], str(new_bin))
                    self.assertEqual(result["data"]["context"]["paths"]["bin_dir"], str(new_bin))
                finally:
                    reopened.stop_runner()
                    if reopened.runner_thread is not None:
                        reopened.runner_thread.join(timeout=2)
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
