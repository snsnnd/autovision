"""Unit and integration tests for VisionCLI Studio desktop bridge and launcher."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from client.bridge import ClientBridgeState, start_bridge_in_background
from vision_cli import xml_store as xs
from vision_cli.config import RuntimeConfig


class ClientBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vcli_client_test_"))
        self.bin_dir = self.tmp / "bin"
        self.project_dir = self.bin_dir / "Project"
        self.state_dir = self.tmp / "state"
        self.static_dir = self.tmp / "dist"
        (self.bin_dir / "Com_dll").mkdir(parents=True)
        for dll in ("BasePackage.dll", "PowerCV.dll", "TCCScript.dll"):
            (self.bin_dir / "Com_dll" / dll).write_bytes(b"MZ")
        self.project_dir.mkdir(parents=True)
        self.state_dir.mkdir(parents=True)
        self.static_dir.mkdir(parents=True)
        (self.static_dir / "index.html").write_text("<html><body>Studio OK</body></html>", encoding="utf-8")

        doc = xs.ProjectDocument.blank(self.project_dir / "Demo_Studio.xml")
        doc.commit(apply=True, backup_root=self.state_dir / "backups", strict=True)

        self.cfg = RuntimeConfig.load(
            bin_dir=self.bin_dir,
            project_dir=self.project_dir,
            state_dir=self.state_dir,
        )
        self.state = ClientBridgeState(self.cfg, static_dir=self.static_dir)
        self.server, self.port, _ = start_bridge_in_background(self.state, port=0)
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        try:
            self.state.stop_runner()
        except Exception:
            pass
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method: str, path: str, body: dict | None = None, *, with_token: bool = True) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if with_token:
            headers["X-Vcli-Bridge-Token"] = self.state.token
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_auth_enforcement_and_static_serving(self) -> None:
        code, payload = self._req("GET", "/api/bootstrap", with_token=False)
        self.assertEqual(code, 401)
        self.assertFalse(payload["ok"])

        with urllib.request.urlopen(f"{self.base_url}/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with urllib.request.urlopen(f"{self.base_url}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("Studio OK", resp.read().decode("utf-8"))

    def test_bootstrap_projects_and_diagnose(self) -> None:
        code, boot = self._req("GET", "/api/bootstrap")
        self.assertEqual(code, 200)
        self.assertTrue(boot["ok"])
        self.assertEqual(boot["data"]["projects_count"], 1)

        code, plist = self._req("GET", "/api/projects")
        self.assertEqual(code, 200)
        self.assertEqual([p["name"] for p in plist["data"]["projects"]], ["Demo_Studio"])

        code, detail = self._req("GET", "/api/projects/detail?name=Demo_Studio")
        self.assertEqual(code, 200)
        self.assertTrue(detail["data"]["validate"]["ok"])

        code, diag = self._req("POST", "/api/projects/diagnose", {"project": "Demo_Studio", "live": False})
        self.assertEqual(code, 200)
        self.assertTrue(diag["ok"])

    def test_media_path_traversal_guard(self) -> None:
        outside = self.tmp / "secret.png"
        outside.write_bytes(b"\x89PNG\r\n\x1a\n")
        allowed = self.state_dir / "client" / "collages" / "ok.png"
        allowed.parent.mkdir(parents=True, exist_ok=True)
        allowed.write_bytes(b"\x89PNG\r\n\x1a\n")

        self.assertIsNone(self.state.is_allowed_media_path(str(outside)))
        self.assertEqual(self.state.is_allowed_media_path(str(allowed)), allowed.resolve())

    def test_hub_auth_preview_and_cli_lazy_import(self) -> None:
        code, prev = self._req(
            "POST",
            "/api/hub/auth",
            {"server": "http://127.0.0.1:18080", "token": "hub_pat_demo_1234", "apply": False},
        )
        self.assertEqual(code, 200)
        self.assertTrue(prev["ok"])
        self.assertFalse(prev["data"]["applied"])
        self.assertFalse((self.state_dir / "hub" / "config.json").exists())

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import vision_cli.cli as c; c.build_parser(); print('PySide6' in sys.modules or 'client.desktop_app' in sys.modules)",
            ],
            cwd=str(HARNESS_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "False")

        # Verify newly added /api/hub/deps-sync returns structured UsageError envelope when hub not configured
        code, sync_err = self._req("POST", "/api/hub/deps-sync", {"project": "Demo_Studio", "apply": False})
        self.assertEqual(code, 400)
        self.assertFalse(sync_err["ok"])
        self.assertEqual(sync_err["returncode"], 2)

    def test_workbench_adapters_topology_and_cli_exec(self) -> None:
        code, adp = self._req("GET", "/api/workbench/adapters")
        self.assertEqual(code, 200)
        self.assertTrue(adp["ok"])
        ids = [a["id"] for a in adp["data"]["adapters"]]
        self.assertIn("mvp", ids)
        self.assertIn("acp", ids)

        code, topo = self._req("GET", "/api/projects/topology?name=Demo_Studio")
        self.assertEqual(code, 200)
        self.assertTrue(topo["ok"])
        self.assertGreaterEqual(len(topo["data"]["components"]), 1)

        code, cli_doc = self._req("POST", "/api/cli/exec", {"command": "project list"})
        self.assertEqual(code, 200)
        self.assertTrue(cli_doc["ok"])
        self.assertEqual(cli_doc["data"]["projects"][0]["name"], "Demo_Studio")

        code, cli_ui = self._req("POST", "/api/cli/exec", {"command": "ui --headless-check"})
        self.assertEqual(code, 200)
        self.assertFalse(cli_ui["ok"])


if __name__ == "__main__":
    unittest.main()
