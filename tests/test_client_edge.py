"""Smoke tests for the AutoVision IPC Edge client (replaced 2026-12-16)."""

from __future__ import annotations

import subprocess
import sys
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from client.bridge import start_bridge_server
from client.desktop_app import launch_desktop_app, resolve_dist_dir


class EdgeClientSmokeTests(unittest.TestCase):
    def test_frontend_bundle_is_present(self) -> None:
        dist = resolve_dist_dir()
        self.assertTrue((dist / "index.html").is_file(), f"missing bundle: {dist}")

    def test_headless_check_reports_ready(self) -> None:
        self.assertEqual(launch_desktop_app(headless_check=True), 0)

    def test_bridge_serves_index(self) -> None:
        server, _state, port = start_bridge_server(
            dist_dir=resolve_dist_dir(), port=0
        )
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/", timeout=10
            ) as resp:
                body = resp.read()
                status = resp.status
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(status, 200)
        self.assertIn(b"<", body)
        self.assertIn(b"root", body.lower())

    def test_cli_parse_does_not_load_client(self) -> None:
        code = (
            "import sys; sys.path.insert(0, '.'); "
            "import vision_cli.cli as c; c.build_parser(); "
            "assert 'client.desktop_app' not in sys.modules, 'client eager-imported'"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
