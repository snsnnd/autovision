"""Workspace CLI contracts; all writes use isolated temporary directories."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli.cli import build_parser, main
from vision_cli.commands.registry import workspace_index, validate_workspace_parser
from vision_cli.config import DEFAULT_BIN_DIR
from vision_cli.domains import workspace as ws
from vision_cli.errors import RuntimeFailure, ValidationError

try:
    REAL_CORE = importlib.import_module("vision_cli.workspace")
except ModuleNotFoundError as error:
    if error.name != "vision_cli.workspace":
        raise
    REAL_CORE = None


class WorkspaceFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        for category in ("project", "dependencies", "machine_config", "evidence"):
            (self.source / category).mkdir(parents=True)
        (self.source / "project" / "Project").mkdir()
        (self.source / "project" / "Project" / "中文.xml").write_bytes(b"unchanged XML\r\n")
        (self.source / "dependencies" / "runtime.bin").write_bytes(bytes(range(256)))
        (self.source / "machine_config" / "runtime.cfg").write_bytes(b"config")
        (self.source / "evidence" / "result.txt").write_bytes(b"not selected by default")
        self.state = self.root / "state"
        self.destination = self.state / "workspaces" / "demo"
        self.bin_dir = self.root / "installed"
        holders = mock.patch.object(ws.xs, "holder_names", return_value=[])
        holders.start()
        self.addCleanup(holders.stop)

    def run_cli(self, action, *args, expected=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["workspace", action, *args, "--bin-dir", str(self.bin_dir),
                       "--state-dir", str(self.state), "--json"])
        result = json.loads(out.getvalue())
        self.assertEqual(rc, expected, result)
        self.assertEqual(result["returncode"], expected)
        self.assertEqual(result["ok"], expected == 0)
        self.assertIn(result["operation"], {"cli.parse", f"workspace.{action}"})
        return result

    def create(self, *args, expected=0):
        return self.run_cli("create", "demo", "--source", str(self.source), *args, expected=expected)


class WorkspaceAdapterTests(WorkspaceFixture):
    def setUp(self):
        super().setUp()
        self.core = types.SimpleNamespace(
            SCHEMA_VERSION=1, WorkspaceError=type("WorkspaceError", (ValueError,), {}),
            build_workspace_manifest=mock.Mock(return_value={"manifest_id": "stub-manifest"}),
            plan_workspace=mock.Mock(return_value={"ok": True, "status": "planned", "dry_run": True}),
            create_workspace=mock.Mock(return_value={"ok": True, "status": "ready", "dry_run": False,
                                                     "copied": [], "already_present": [], "state": {}}),
            verify_workspace=mock.Mock(return_value={"ok": True, "status": "verified", "dry_run": True}),
        )
        patch = mock.patch.object(ws, "_core", return_value=(self.core, "workspace"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_preview_only_calls_build_and_plan(self):
        for action in ("plan", "create"):
            result = self.run_cli(action, "demo", "--source", str(self.source), "--category", "project",
                                  "--category", "dependencies")
            self.assertFalse(result["data"]["applied"])
            self.assertEqual(result["data"]["effect_tier"], "previewed")
            self.core.build_workspace_manifest.assert_called_with(
                self.source, inventory=None, categories=["project", "dependencies"])
            self.core.plan_workspace.assert_called_with({"manifest_id": "stub-manifest"}, self.destination)
            self.core.create_workspace.assert_not_called()
        self.assertFalse((self.destination / ".workspace").exists())

    def test_apply_uses_explicit_boolean_and_readonly_verification(self):
        data = self.create("--apply")["data"]
        self.assertTrue(data["applied"])
        self.assertTrue(data["persisted_to_disk"])
        self.assertEqual(data["effect_tier"], "applied_to_disk")
        self.assertFalse(data["hub_connected"])
        self.assertFalse(data["host_activated"])
        self.core.create_workspace.assert_called_once_with({"manifest_id": "stub-manifest"}, self.destination, apply=True)
        self.core.verify_workspace.assert_called_once_with(self.destination, apply=False)
        self.assertEqual(data["verification_scope"], "manifest_listed_files")

    def test_inventory_with_optional_source_override(self):
        path = self.root / "inventory.json"
        inventory = {"schema_version": 1, "root": str(self.source), "files": []}
        path.write_text(json.dumps(inventory), encoding="utf-8")
        self.run_cli("plan", "demo", "--inventory", str(path))
        self.core.build_workspace_manifest.assert_called_with(None, inventory=inventory, categories=None)
        self.run_cli("plan", "demo", "--inventory", str(path), "--source", str(self.source))
        self.core.build_workspace_manifest.assert_called_with(self.source, inventory=inventory, categories=None)
        path.write_text("{bad", encoding="utf-8")
        self.run_cli("plan", "demo", "--inventory", str(path), expected=2)

    def test_holder_conflict_and_preview_hint(self):
        with mock.patch.object(ws.xs, "holder_names", return_value=["MVPlatform.exe"]):
            self.assertEqual(self.create()["data"]["holders"], ["MVPlatform.exe"])
            self.create("--apply", expected=3)
        self.core.create_workspace.assert_not_called()
        self.assertFalse((self.destination / ".workspace").exists())

    def test_blocked_plan_never_calls_create(self):
        self.core.plan_workspace.return_value = {"ok": False, "errors": [{"code": "preflight_failed"}]}
        self.assertEqual(self.create("--apply", expected=3)["data"]["errors"][0]["code"], "preflight_failed")
        self.core.create_workspace.assert_not_called()

    def test_failed_apply_and_final_verify_are_partial(self):
        self.core.create_workspace.return_value = {"ok": False, "copied": ["a"], "state": {"status": "failed"}}
        self.assertTrue(self.create("--apply", expected=4)["partial"])
        self.core.create_workspace.return_value = {"ok": True, "state": {"status": "ready"}}
        self.core.verify_workspace.return_value = {"ok": False, "errors": [{"code": "hash_mismatch"}]}
        self.assertTrue(self.create("--apply", expected=4)["partial"])
        self.run_cli("verify", "demo", expected=4)
        self.core.verify_workspace.assert_called_with(self.destination, apply=False)

    def test_exception_after_metadata_write_retains_partial_receipt(self):
        def failing_create(*args, **kwargs):
            (self.destination / ".workspace").mkdir(parents=True)
            raise OSError("metadata write failed")

        self.core.create_workspace.side_effect = failing_create
        result = self.create("--apply", expected=5)
        self.assertTrue(result["partial"])
        self.assertEqual(result["data"]["target_dir"], str(self.destination))
        self.assertTrue((self.destination / ".workspace").exists())

    def test_links_and_reparse_points_are_not_hidden_by_resolve(self):
        for mode, attributes in ((0o120777, 0), (0o100644, 0x400)):
            info = types.SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
            with mock.patch.object(Path, "lstat", return_value=info):
                with self.assertRaises(ValidationError):
                    ws._checked_path(self.destination)

    def test_typed_core_errors_and_bad_return_shape(self):
        self.core.build_workspace_manifest.side_effect = self.core.WorkspaceError("invalid manifest")
        self.assertEqual(self.create(expected=2)["phase"], "parse")
        self.core.build_workspace_manifest.side_effect = None
        self.core.plan_workspace.return_value = []
        self.assertEqual(self.create(expected=5)["phase"], "runtime")
        self.core.verify_workspace.side_effect = self.core.WorkspaceError("bad metadata")
        self.assertEqual(self.run_cli("verify", "demo", expected=4)["phase"], "validation")

    def test_names_overlap_install_protection_and_parser_errors(self):
        for name in ("../escape", "a/b", "a\\b", "..", "CON", "LPT1.txt", "trail."):
            self.run_cli("create", name, "--source", str(self.source), "--apply", expected=2)
        for root in (DEFAULT_BIN_DIR, self.bin_dir, self.source):
            self.run_cli("create", "demo", "--source", str(self.source), "--root", str(root), "--apply", expected=2)
        for action, args in (("create", ["demo"]), ("plan", ["demo", "--apply"]),
                             ("verify", ["demo", "--apply"]), ("status", []),
                             ("plan", ["demo", "--category", "invalid"])):
            self.assertEqual(self.run_cli(action, *args, expected=2)["phase"], "parse")
        self.assertFalse((self.destination / ".workspace").exists())

    def test_status_is_metadata_only_and_missing_is_success(self):
        self.assertEqual(self.run_cli("status", "demo")["data"]["state"], "missing")
        self.assertFalse((self.destination / ".workspace").exists())
        meta = self.destination / ".workspace"
        meta.mkdir(parents=True)
        self.assertEqual(self.run_cli("status", "demo")["data"]["state"], "partial")
        manifest = {"schema_version": 1, "kind": "vision-workspace", "manifest_id": "stub", "files": []}
        (meta / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (meta / "state.json").write_text(json.dumps({"schema_version": 1, "manifest_id": "stub", "status": "ready"}),
                                        encoding="utf-8")
        data = self.run_cli("status", "demo")["data"]
        self.assertEqual(data["state"], "unverified")
        self.assertEqual(data["recorded_status"], "ready")
        self.assertFalse(data["integrity_checked"])
        self.core.verify_workspace.assert_not_called()
        (meta / "manifest.json").write_text("{bad", encoding="utf-8")
        self.run_cli("status", "demo", expected=4)

    def test_registry_parser_and_generated_index(self):
        parser = build_parser()
        domains = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        actions = next(a for a in domains.choices["workspace"]._actions
                       if isinstance(a, argparse._SubParsersAction))
        validate_workspace_parser(actions.choices)
        self.assertEqual(json.loads((ROOT / "docs/cli/generated/workspace-index.json").read_text(encoding="utf-8")),
                         workspace_index())
        actions.choices["create"].set_defaults(op="wrong")
        with self.assertRaises(ValueError):
            validate_workspace_parser(actions.choices)

    def test_subprocess_json_parse_error_and_text_help(self):
        for args in (["workspace", "create", "--json"], ["workspace", "create", "--help"]):
            proc = subprocess.run([sys.executable, "-m", "vision_cli", *args], cwd=ROOT,
                                  capture_output=True, encoding="utf-8")
            if "--json" in args:
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(json.loads(proc.stdout)["operation"], "cli.parse")
            else:
                self.assertEqual(proc.returncode, 0)
                self.assertIn("--inventory", proc.stdout)
            self.assertNotIn("Traceback", proc.stdout + proc.stderr)


class CoreDiscoveryTests(unittest.TestCase):
    def test_priority_and_workspace_store_compatibility(self):
        api = types.SimpleNamespace(SCHEMA_VERSION=1, WorkspaceError=ValueError,
                                    **{name: mock.Mock() for name in ws.CORE_FUNCTIONS})
        with mock.patch.object(ws.importlib, "import_module", return_value=api) as load:
            self.assertEqual(ws._core(), (api, "workspace"))
            load.assert_called_once_with("vision_cli.workspace")
        with mock.patch.object(ws.importlib, "import_module", side_effect=[
                ModuleNotFoundError(name="vision_cli.workspace"), api]):
            self.assertEqual(ws._core(), (api, "workspace_store"))

    def test_missing_broken_and_incompatible_core_fail_closed(self):
        for effect in ([ModuleNotFoundError(name="vision_cli.workspace"),
                        ModuleNotFoundError(name="vision_cli.workspace_store")],
                       ModuleNotFoundError(name="dependency")):
            with mock.patch.object(ws.importlib, "import_module", side_effect=effect):
                with self.assertRaises(RuntimeFailure):
                    ws._core()
        with mock.patch.object(ws.importlib, "import_module", return_value=types.SimpleNamespace()):
            with self.assertRaises(RuntimeFailure):
                ws._core()


@unittest.skipIf(REAL_CORE is None, "Workspace core is provided by the independent core increment")
class WorkspaceCoreIntegrationTests(WorkspaceFixture):
    def test_split_create_idempotent_verify_status_and_conflict(self):
        preview = self.create()["data"]
        self.assertEqual(preview["totals"]["file_count"], 3)
        self.assertFalse((self.destination / ".workspace").exists())
        first = self.create("--apply")["data"]
        self.assertEqual(len(first["copied"]), 3)
        self.assertTrue(first["verification"]["ok"])
        second = self.create("--apply")["data"]
        self.assertEqual(second["copied"], [])
        self.assertEqual(len(second["already_present"]), 3)
        self.assertEqual((self.destination / "Project/中文.xml").read_bytes(), b"unchanged XML\r\n")
        self.assertFalse((self.destination / "result.txt").exists())
        before = (self.destination / ".workspace/state.json").read_bytes()
        self.run_cli("verify", "demo")
        status = self.run_cli("status", "demo")["data"]
        self.assertEqual(status["recorded_status"], "ready")
        self.assertFalse(status["integrity_checked"])
        self.assertEqual((self.destination / ".workspace/state.json").read_bytes(), before)
        (self.destination / "runtime.bin").write_bytes(b"different")
        self.create("--apply", expected=3)
        self.run_cli("verify", "demo", expected=4)
        self.assertEqual((self.destination / "runtime.bin").read_bytes(), b"different")

    def test_categories_inventory_and_manifest_only_verification_scope(self):
        self.create("--category", "project", "--apply")
        self.assertFalse((self.destination / "runtime.bin").exists())
        (self.destination / "unlisted.txt").write_bytes(b"outside manifest scope")
        self.assertEqual(self.run_cli("verify", "demo")["data"]["verification_scope"], "manifest_listed_files")
        inventory = {"schema_version": 1, "root": str(self.source / "project"),
                     "files": [{"category": "project", "path": "Project/中文.xml", "size": len(b"unchanged XML\r\n")} ]}
        inventory_path = self.root / "inventory.json"
        inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
        self.run_cli("create", "from-inventory", "--inventory", str(inventory_path), "--apply")
        self.assertEqual((self.state / "workspaces/from-inventory/Project/中文.xml").read_bytes(), b"unchanged XML\r\n")


if __name__ == "__main__":
    unittest.main()
