"""Automated tests for AutoVision Engineer Studio v2 (studio/bridge.py & studio/web)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from studio.bridge import start_bridge_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_get(url: str) -> dict:
    with urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post(url: str, payload: dict) -> dict:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestStudioClient(unittest.TestCase):
    def test_dist_built_and_zero_demo_hardcoding(self) -> None:
        dist_index = REPO_ROOT / "studio" / "dist" / "index.html"
        self.assertTrue(dist_index.is_file(), "studio/dist/index.html must exist after npm run build")

        src_root = REPO_ROOT / "studio" / "web" / "src"
        for f in src_root.rglob("*.ts*"):
            text = f.read_text(encoding="utf-8")
            self.assertNotIn("DEMO_", text, f"Found hardcoded DEMO_ data in {f}")

    def test_v2_endpoints_and_onboarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj_dir = tmp_path / "projects"
            state_dir = tmp_path / "state"
            bin_dir = tmp_path / "bin"
            proj_dir.mkdir()
            state_dir.mkdir()
            bin_dir.mkdir()

            (proj_dir / "LineA_MetalOCR").mkdir()
            (proj_dir / "LineB_PinSolder").mkdir()

            server, state, port = start_bridge_server(REPO_ROOT / "studio" / "dist", port=0)
            try:
                state.project_dir = str(proj_dir)
                state.state_dir = str(state_dir)
                state.bin_dir = str(bin_dir)

                base = f"http://127.0.0.1:{port}"

                # 1. first_run check
                ctx1 = _http_get(f"{base}/api/studio/context")
                self.assertTrue(ctx1["ok"])
                self.assertTrue(ctx1["data"]["first_run"])

                # 2. onboarding complete
                done = _http_post(
                    f"{base}/api/studio/onboarding/complete",
                    {
                        "engineer_name": "测试工程师",
                        "project_dir": str(proj_dir),
                        "state_dir": str(state_dir),
                        "bin_dir": str(bin_dir),
                    },
                )
                self.assertTrue(done["ok"])
                self.assertFalse(done["data"]["context"]["first_run"])
                self.assertTrue((state_dir / "studio_client.json").is_file())

                # 3. projects/manage
                pm = _http_get(f"{base}/api/studio/projects/manage")
                self.assertTrue(pm["ok"])
                self.assertEqual(len(pm["data"]["projects"]), 2)

                # 4. projects/current
                cur = _http_get(f"{base}/api/studio/projects/current?project=LineA_MetalOCR")
                self.assertTrue(cur["ok"])
                self.assertEqual(cur["data"]["project"], "LineA_MetalOCR")

                # 5. remote/ipc
                ripc = _http_get(f"{base}/api/studio/remote/ipc?project=LineA_MetalOCR&target=local")
                self.assertTrue(ripc["ok"])
                self.assertIn("waveform", ripc["data"])
                self.assertIn("sentinel_logs", ripc["data"])
                remote = _http_get(f"{base}/api/studio/remote/ipc?target=unconnected")
                self.assertIsNone(remote["data"]["online"])
                self.assertEqual(remote["data"]["sentinel_logs"], [])

                # 6. releases
                rel = _http_get(f"{base}/api/studio/releases?project=LineA_MetalOCR")
                self.assertTrue(rel["ok"])
                self.assertIn("versions", rel["data"])
                self.assertIn("environments", rel["data"])

                memo = _http_post(f"{base}/api/studio/knowledge/memo", {"key": "focus", "value": "校准焦距"})
                self.assertTrue(memo["ok"])
                knowledge = _http_get(f"{base}/api/studio/knowledge")["data"]
                self.assertEqual(knowledge["memos"][0]["text"], "校准焦距")
                self.assertTrue(knowledge["skills"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
