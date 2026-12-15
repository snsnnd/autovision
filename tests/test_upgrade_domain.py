"""Contract tests for the self-upgrade domain (local zip + script bridge)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from vision_cli.config import RuntimeConfig
from vision_cli.domains import upgrade as up
from vision_cli.errors import ValidationError


class ArtifactPickTests(unittest.TestCase):
    def test_prefers_matching_vcli_zip(self) -> None:
        artifacts = [
            {"artifact_id": "a", "name": "vcli-0.1.0-win64-20261213.zip", "size": 10},
            {"artifact_id": "b", "name": "report.json", "size": 100},
        ]
        chosen, count = up._pick_artifact(artifacts, "vcli-*-win64-*.zip")
        self.assertEqual(chosen["artifact_id"], "a")
        self.assertEqual(count, 1)

    def test_falls_back_to_vcli_zip(self) -> None:
        artifacts = [{"id": "b", "name": "vcli.zip", "size": 1}]
        chosen, _count = up._pick_artifact(artifacts, "does-not-match-*.zip")
        self.assertEqual(chosen["id"], "b")

    def test_rejects_when_no_vcli_artifact(self) -> None:
        with self.assertRaises(ValidationError):
            up._pick_artifact([{"name": "report.json"}], "vcli-*.zip")


@unittest.skipUnless(os.name == "nt", "vcli upgrade runs Windows PowerShell")
class UpgradeApplyTests(unittest.TestCase):
    def _write_script(self, root: Path, name: str, body: str) -> Path:
        path = root / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_apply_parses_script_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / "pkg.zip"
            package.write_bytes(b"fake")
            script = self._write_script(
                root,
                "ok.ps1",
                "param([string]$Root,[string]$Zip,[switch]$Apply,[switch]$SkipDaemon,"
                "[switch]$SkipTask,[switch]$NoElevationCheck,[switch]$Json,[string]$StateDir)\n"
                "Write-Output '{\"ok\":true,\"mode\":\"upgrade\",\"to_release\":\"fake\"}'\n"
                "exit 0\n",
            )
            cfg = RuntimeConfig.load(state_dir=root / "state")
            result = up.upgrade(
                cfg,
                zip_path=str(package),
                root=str(root / "install"),
                apply=True,
                script_path=str(script),
                skip_daemon=True,
                skip_task=True,
                no_elevation_check=True,
                timeout_seconds=60,
            )
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.data["applied"])
            self.assertTrue(result.data["upgrade"]["ok"])
            self.assertEqual(result.data["upgrade"]["to_release"], "fake")

    def test_apply_reports_rollback_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / "pkg.zip"
            package.write_bytes(b"fake")
            script = self._write_script(
                root,
                "fail.ps1",
                "param([string]$Root,[string]$Zip,[switch]$Apply,[switch]$SkipDaemon,"
                "[switch]$SkipTask,[switch]$NoElevationCheck,[switch]$Json,[string]$StateDir)\n"
                "Write-Output '{\"ok\":false,\"rolled_back\":true,\"error\":\"simulated\"}'\n"
                "exit 2\n",
            )
            cfg = RuntimeConfig.load(state_dir=root / "state")
            result = up.upgrade(
                cfg,
                zip_path=str(package),
                root=str(root / "install"),
                apply=True,
                script_path=str(script),
                skip_daemon=True,
                skip_task=True,
                no_elevation_check=True,
                timeout_seconds=60,
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.phase, "check")
            self.assertIn("simulated", str(result.error))


if __name__ == "__main__":
    unittest.main()
