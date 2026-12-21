"""Split installer/runtime update contract tests for AutoVision Edge."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from vision_cli import edge_update as eu
from vision_cli.errors import ValidationError


def _runtime_zip(path: Path, *, extra: dict[str, str] | None = None, missing: str = "") -> str:
    files = {
        "runtime.json": '{"version":"test"}',
        "vision-bridge/vision-client.exe": "client",
        "vision-bridge/vision-bridge.exe": "bridge",
        "vcli_onedir/vcli.exe": "cli",
        "bootstrap/ssh-bootstrap/bootstrap-windows.ps1": "ssh-ca",
    }
    if missing:
        files.pop(missing)
    if extra:
        files.update(extra)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class EdgeUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "AutoVisionEdge"
        self.root.mkdir()
        (self.root / "AutoVisionEdge.exe").write_bytes(b"launcher")
        (self.root / "state").mkdir()
        (self.root / "state" / "ipc_client.json").write_text('{"instances":[]}', encoding="utf-8")
        old = self.root / "releases" / "8.0.0-1" / "vision-bridge"
        old.mkdir(parents=True)
        (old / "vision-client.exe").write_text("old-client", encoding="utf-8")
        (old / "vision-bridge.exe").write_text("old-bridge", encoding="utf-8")
        (self.root / "releases" / "8.0.0-1" / "vcli_onedir").mkdir()
        (self.root / "releases" / "8.0.0-1" / "vcli_onedir" / "vcli.exe").write_text("old", encoding="utf-8")
        (self.root / "current.txt").write_text("8.0.0-1", encoding="utf-8")
        self.pkg = Path(self._tmp.name) / "AutoVisionEdge-runtime-8.0.0-2.zip"
        self.sha = _runtime_zip(self.pkg)
        self.manifest_path = Path(self._tmp.name) / "latest.json"
        self._write_manifest("8.0.0-2", self.pkg.name, self.sha, self.pkg.stat().st_size)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_manifest(self, version: str, filename: str, sha: str, size: int, **extra) -> None:
        manifest = {
            "schema": 1, "channel": "stable", "version": version,
            "runtime": {"filename": filename, "size": size, "sha256": sha},
            "min_bootstrap": 1, "notes": "test", **extra,
        }
        self.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_preview_does_not_write_and_check_reports_version(self) -> None:
        info = eu.check_update(self.root, self.manifest_path)
        self.assertEqual(info["current_version"], "8.0.0-1")
        self.assertEqual(info["latest_version"], "8.0.0-2")
        self.assertTrue(info["update_available"])
        preview = eu.apply_update(self.root, self.manifest_path, apply=False)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["effect_tier"], "previewed")
        self.assertEqual(eu.current_version(self.root), "8.0.0-1")
        self.assertFalse((self.root / "releases" / "8.0.0-2").exists())
        self.assertFalse((self.root / "updates").exists())

    def test_apply_verifies_extracts_switches_and_preserves_state(self) -> None:
        result = eu.apply_update(self.root, self.manifest_path, apply=True, keep_releases=1)
        self.assertTrue(result["applied"])
        self.assertEqual(result["previous_version"], "8.0.0-1")
        self.assertEqual(eu.current_version(self.root), "8.0.0-2")
        release = self.root / "releases" / "8.0.0-2"
        self.assertEqual((release / "vision-bridge" / "vision-client.exe").read_text(), "client")
        self.assertEqual((self.root / "state" / "ipc_client.json").read_text(), '{"instances":[]}')
        self.assertTrue((self.root / "updates" / "last.json").is_file())
        self.assertFalse((self.root / "releases" / "8.0.0-1").exists())
        self.assertFalse((self.root / "releases" / "8.0.0-2" / "runtime.json").read_text() == "")
        again = eu.apply_update(self.root, self.manifest_path, apply=True)
        self.assertFalse(again["applied"])
        self.assertEqual(again["effect_tier"], "noop")

    def test_bad_checksum_and_missing_launcher_leave_installation_unchanged(self) -> None:
        self._write_manifest("8.0.0-2", self.pkg.name, "0" * 64, self.pkg.stat().st_size)
        with self.assertRaisesRegex(Exception, "SHA-256"):
            eu.apply_update(self.root, self.manifest_path, apply=True)
        self.assertEqual(eu.current_version(self.root), "8.0.0-1")
        self.assertFalse((self.root / "releases" / "8.0.0-2").exists())
        (self.root / "AutoVisionEdge.exe").unlink()
        self._write_manifest("8.0.0-2", self.pkg.name, self.sha, self.pkg.stat().st_size)
        with self.assertRaisesRegex(ValidationError, "稳定启动器"):
            eu.apply_update(self.root, self.manifest_path, apply=True)

    def test_zip_traversal_and_missing_entry_are_rejected(self) -> None:
        bad = Path(self._tmp.name) / "bad.zip"
        sha = _runtime_zip(bad, extra={"../escape.txt": "bad"})
        self._write_manifest("8.0.0-3", bad.name, sha, bad.stat().st_size)
        with self.assertRaisesRegex(ValidationError, "非法路径|越界"):
            eu.apply_update(self.root, self.manifest_path, apply=True)
        self.assertEqual(eu.current_version(self.root), "8.0.0-1")
        self.assertFalse((self.root / "escape.txt").exists())
        missing = Path(self._tmp.name) / "missing.zip"
        sha = _runtime_zip(missing, missing="vcli_onedir/vcli.exe")
        self._write_manifest("8.0.0-4", missing.name, sha, missing.stat().st_size)
        with self.assertRaisesRegex(ValidationError, "缺少必要文件"):
            eu.apply_update(self.root, self.manifest_path, apply=True)
        self.assertEqual(eu.current_version(self.root), "8.0.0-1")

    def test_version_comparison_natural_and_older_is_not_update(self) -> None:
        self.assertTrue(eu.is_newer("8.0.0-20261221", "8.0.0-20261220"))
        self.assertFalse(eu.is_newer("8.0.0-20261219", "8.0.0-20261220"))
        self._write_manifest("8.0.0-0", self.pkg.name, self.sha, self.pkg.stat().st_size)
        self.assertFalse(eu.check_update(self.root, self.manifest_path)["update_available"])


if __name__ == "__main__":
    unittest.main()
