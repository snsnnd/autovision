"""Workspace v1 contracts; all data lives in temporary isolated directories."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vision_cli import workspace as ws


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "split"
        self.target = self.root / "isolated"
        self.write(self.source / "project/Project/Demo.xml", b"<demo/>")
        self.write(self.source / "project/Project/Demo/script.c", b"int main() {}")
        self.write(self.source / "dependencies/Com_dll/Example.dll", b"\x00runtime\xff")
        self.write(self.source / "dependencies/MVPlatform.exe", b"inert fixture")
        self.write(self.source / "machine_config/site.cfg", b"camera=1")
        self.write(self.source / "evidence/Log/run.log", b"log")
        self.write(self.source / "unknown/other.dat", b"unknown")
        self.manifest = ws.build_workspace_manifest(self.source)

    @staticmethod
    def write(path, raw):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    @staticmethod
    def resign(manifest):
        manifest["manifest_id"] = ws._manifest_id(manifest)
        return manifest

    def snapshot(self, root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def apply(self):
        return ws.create_workspace(self.manifest, self.target, apply=True)

    def inventory(self):
        root = self.root / "original-layout"
        files = []
        for category in ws.CATEGORIES:
            directory = self.source / category
            for path in directory.rglob("*"):
                if path.is_file():
                    relative = path.relative_to(directory).as_posix()
                    self.write(root / relative, path.read_bytes())
                    files.append({"path": relative, "category": category, "size": path.stat().st_size,
                                  "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                  "hash_status": "hashed", "reason": "fixture"})
        return {"schema_version": 1, "root": str(root), "files": files, "warnings": []}

    def test_split_manifest_deterministic_json_and_default_categories(self):
        self.assertEqual(self.manifest, ws.build_workspace_manifest(self.source))
        self.assertEqual(self.manifest, json.loads(json.dumps(self.manifest)))
        self.assertEqual(5, len(self.manifest["files"]))
        self.assertEqual(2, len(self.manifest["excluded"]))
        self.assertEqual(set(ws.DEFAULT_CATEGORIES), {f["category"] for f in self.manifest["files"]})
        for item in self.manifest["files"]:
            source = Path(self.manifest["sources"][item["category"]]) / item["source_path"]
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), item["sha256"])

    def test_delivery_identity_excludes_local_source_paths_and_records_environment(self):
        first = ws.build_workspace_manifest(self.source, environment={"runtime": "mv-2026", "arch": "x64"})
        relocated = self.root / "relocated"
        shutil.copytree(self.source, relocated)
        second = ws.build_workspace_manifest(relocated, environment={"runtime": "mv-2026", "arch": "x64"})
        self.assertEqual(first["delivery_id"], second["delivery_id"])
        self.assertNotEqual(first["manifest_id"], second["manifest_id"])
        self.assertEqual({"runtime": "mv-2026", "arch": "x64"}, first["environment"])

        manifest = ws.build_workspace_manifest(directories={"project": self.source / "project"}, categories="project")
        self.assertEqual(2, len(manifest["files"]))
        self.assertTrue(ws.create_workspace(manifest, self.target, apply=True)["ok"])

    def test_environment_preflight_reports_required_runtime_and_architecture(self):
        manifest = ws.build_workspace_manifest(
            self.source,
            environment={"runtime_entry": "dependencies/MVPlatform.exe",
                         "required_files": ["dependencies/MVPlatform.exe", "missing.dll"],
                         "architecture": "definitely-not-this-machine"},
        )
        plan = ws.plan_workspace(manifest, self.target)
        self.assertFalse(plan["ok"])
        self.assertTrue(plan["integrity_ok"])
        self.assertEqual("failed", plan["preflight"]["status"])
        self.assertFalse(plan["preflight"]["ok"])

        manifest = ws.build_workspace_manifest(self.source, categories=("unknown", "evidence", "evidence"))
        self.assertEqual(["evidence", "unknown"], manifest["categories"])
        result = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(result["ok"])
        self.assertTrue((self.target / "Log/run.log").is_file())
        self.assertFalse((self.target / "Project/Demo.xml").exists())

    def test_inventory_v1_compatibility_and_relocation(self):
        inventory = self.inventory()
        original = Path(inventory["root"])
        relocated = self.root / "relocated"
        original.rename(relocated)
        manifest = ws.build_workspace_manifest(relocated, inventory=inventory)
        self.assertEqual([f["path"] for f in self.manifest["files"]], [f["path"] for f in manifest["files"]])
        self.assertTrue(ws.create_workspace(manifest, self.target, apply=True)["ok"])

    def test_inventory_unhashed_entries_are_fully_hashed(self):
        inventory = self.inventory()
        for item in inventory["files"]:
            item["sha256"] = None
            item["hash_status"] = "disabled"
        manifest = ws.build_workspace_manifest(inventory=inventory)
        self.assertTrue(all(len(item["sha256"]) == 64 for item in manifest["files"]))

    def test_inventory_stale_digest_or_size_rejected(self):
        for field, bad in (("sha256", "0" * 64), ("size", 999), ("size", "7")):
            inventory = self.inventory()
            inventory["files"][0][field] = bad
            with self.subTest(field=field), self.assertRaises(ws.WorkspaceError):
                ws.build_workspace_manifest(inventory=inventory)

    def test_inventory_warnings_are_preserved(self):
        inventory = self.inventory()
        inventory["warnings"] = [{"path": "omitted", "code": "symlink_skipped", "message": "warning"}]
        self.assertEqual(inventory["warnings"], ws.build_workspace_manifest(inventory=inventory)["warnings"])

    def test_default_preview_does_not_create_target_or_state(self):
        before = self.snapshot(self.source)
        plan = ws.plan_workspace(self.manifest, self.target)
        result = ws.create_workspace(self.manifest, self.target)
        self.assertEqual("planned", plan["status"])
        self.assertEqual(5, plan["totals"]["copy_count"])
        self.assertTrue(result["dry_run"])
        self.assertFalse(self.target.exists())
        self.assertEqual(before, self.snapshot(self.source))

    def test_apply_materializes_independent_copies_and_metadata(self):
        before = self.snapshot(self.source)
        result = self.apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual("ready", result["status"])
        self.assertEqual(5, len(result["copied"]))
        self.assertEqual(before, self.snapshot(self.source))
        self.assertFalse((self.target / "Log").exists())
        for item in self.manifest["files"]:
            self.assertEqual(item["sha256"], hashlib.sha256((self.target / item["path"]).read_bytes()).hexdigest())
        meta = self.target / ws.METADATA_DIR
        self.assertEqual(self.manifest, json.loads((meta / "manifest.json").read_text(encoding="utf-8")))
        state = json.loads((meta / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(["materializing", "ready"], [e["status"] for e in state["history"]])
        self.assertTrue((meta / "plan.json").is_file())
        (self.target / "Project/Demo.xml").write_bytes(b"copy changed")
        self.assertEqual(before, self.snapshot(self.source))

    def test_repeat_apply_is_idempotent(self):
        self.apply()
        original_plan = (self.target / ".workspace/plan.json").read_bytes()
        result = self.apply()
        self.assertTrue(result["ok"], result)
        self.assertEqual([], result["copied"])
        self.assertEqual(5, len(result["already_present"]))
        self.assertEqual(original_plan, (self.target / ".workspace/plan.json").read_bytes())

    def test_source_target_overlap_in_both_directions_and_split_container(self):
        for target in (self.source, self.source / "new-workspace", self.source / "project", self.root):
            with self.subTest(target=target), self.assertRaises(ws.WorkspaceError):
                ws.create_workspace(self.manifest, target, apply=True)
        self.assertFalse((self.source / "new-workspace").exists())

    def test_target_conflict_blocks_every_copy_and_keeps_existing_file(self):
        self.write(self.target / "Project/Demo.xml", b"different")
        before = self.snapshot(self.target)
        result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual("blocked", result["status"])
        self.assertEqual(before, self.snapshot(self.target))
        self.assertFalse((self.target / ".workspace").exists())

    def test_existing_identical_target_file_is_not_rewritten(self):
        self.write(self.target / "Project/Demo.xml", b"<demo/>")
        old_mtime = (self.target / "Project/Demo.xml").stat().st_mtime_ns
        result = self.apply()
        self.assertTrue(result["ok"])
        self.assertIn("Project/Demo.xml", result["already_present"])
        self.assertEqual(old_mtime, (self.target / "Project/Demo.xml").stat().st_mtime_ns)

    def test_source_mutation_or_missing_blocks_apply(self):
        source = self.source / "project/Project/Demo.xml"
        source.write_bytes(b"<fake/>")  # Same size, different digest.
        self.assertFalse(self.apply()["ok"])
        self.assertFalse(self.target.exists())
        source.unlink()
        self.assertFalse(self.apply()["ok"])
        self.assertFalse(self.target.exists())

    def test_untrusted_paths_rejected_even_with_recomputed_manifest_id(self):
        for path in ("../escape", "a/../../escape", "/absolute", "C:/drive", "C:relative", "\\\\server\\share",
                     "a\\..\\escape", "x:stream", "a/./b", "a//b", "trailing.", "space ", "NUL.txt",
                     "COM1", "a/PRN.xml", "bad\x00name", "bad?name", ".workspace/state.json", ".WORKSPACE/owned"):
            manifest = copy.deepcopy(self.manifest)
            manifest["files"][0]["path"] = path
            self.resign(manifest)
            with self.subTest(path=path), self.assertRaises(ws.WorkspaceError):
                ws.create_workspace(manifest, self.target, apply=True)
        self.assertFalse(self.target.exists())

    def test_source_traversal_and_case_file_directory_collisions_rejected(self):
        for mode in ("source_escape", "duplicate", "case_alias", "file_parent"):
            manifest = copy.deepcopy(self.manifest)
            if mode == "source_escape":
                manifest["files"][0]["source_path"] = "../escape"
            else:
                extra = copy.deepcopy(manifest["files"][0])
                extra["path"] = {"duplicate": extra["path"], "case_alias": extra["path"].upper(), "file_parent": extra["path"] + "/child"}[mode]
                manifest["files"].append(extra)
            self.resign(manifest)
            with self.subTest(mode=mode), self.assertRaises(ws.WorkspaceError):
                ws.plan_workspace(manifest, self.target)

    def test_split_categories_cannot_silently_overwrite_one_another(self):
        self.write(self.source / "dependencies/Project/Demo.xml", b"duplicate")
        with self.assertRaises(ws.WorkspaceError):
            ws.build_workspace_manifest(self.source)

    def test_apply_requires_boolean_and_manifest_id_is_checked(self):
        for value in ("true", 1, None):
            with self.subTest(value=value), self.assertRaises(ws.WorkspaceError):
                ws.create_workspace(self.manifest, self.target, apply=value)
        manifest = copy.deepcopy(self.manifest)
        manifest["files"][0]["sha256"] = "f" * 64
        with self.assertRaises(ws.WorkspaceError):
            ws.plan_workspace(manifest, self.target)

    def test_verify_read_only_and_independent_of_source(self):
        self.apply()
        before = self.snapshot(self.target)
        shutil.rmtree(self.source)
        result = ws.verify_workspace(self.target)
        self.assertTrue(result["ok"])
        self.assertEqual(5, len(result["verified"]))
        self.assertEqual(before, self.snapshot(self.target))
        recorded = ws.verify_workspace(self.target, apply=True)
        self.assertEqual("verified", recorded["state"]["status"])

    def test_verify_detects_tamper_missing_and_records_only_explicitly(self):
        self.apply()
        (self.target / "Project/Demo.xml").write_bytes(b"<fake/>")
        (self.target / "site.cfg").unlink()
        before = (self.target / ".workspace/state.json").read_bytes()
        result = ws.verify_workspace(self.target)
        self.assertFalse(result["ok"])
        self.assertEqual({"hash_mismatch", "missing_file"}, {e["code"] for e in result["errors"]})
        self.assertEqual(before, (self.target / ".workspace/state.json").read_bytes())
        recorded = ws.verify_workspace(self.target, apply=True)
        self.assertEqual("verification_failed", recorded["state"]["status"])
        self.assertEqual(b"<fake/>", (self.target / "Project/Demo.xml").read_bytes())

    def test_verify_external_manifest_is_read_only_without_workspace(self):
        result = ws.verify_workspace(self.target, manifest=self.manifest)
        self.assertFalse(result["ok"])
        self.assertFalse(self.target.exists())
        with self.assertRaises(ws.WorkspaceError):
            ws.verify_workspace(self.target, manifest=self.manifest, apply=True)
        self.assertFalse(self.target.exists())

    def test_existing_metadata_cannot_be_adopted_or_overwritten(self):
        self.write(self.target / ".workspace/state.json", b'{"unrelated": true}')
        before = self.snapshot(self.target)
        with self.assertRaises(ws.WorkspaceError):
            self.apply()
        self.assertEqual(before, self.snapshot(self.target))

    def test_existing_workspace_manifest_conflict(self):
        self.apply()
        before = self.snapshot(self.target)
        manifest = ws.build_workspace_manifest(self.source, categories="project")
        with self.assertRaises(ws.WorkspaceError):
            ws.create_workspace(manifest, self.target, apply=True)
        self.assertEqual(before, self.snapshot(self.target))

    def test_failed_copy_is_cleaned_and_state_is_failed_then_retryable(self):
        def fail(src, dst, length):
            dst.write(b"partial")
            raise OSError("simulated write failure")
        with patch.object(ws.shutil, "copyfileobj", side_effect=fail):
            result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual("failed", result["state"]["status"])
        self.assertFalse((self.target / result["errors"][0]["path"]).exists())
        self.assertTrue(self.apply()["ok"])

    def test_post_copy_hash_verification_is_mandatory(self):
        def corrupt(src, dst, length):
            dst.write(b"X" * len(src.read()))
        with patch.object(ws.shutil, "copyfileobj", side_effect=corrupt):
            result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual("failed", result["state"]["status"])
        self.assertFalse((self.target / result["errors"][0]["path"]).exists())

    def test_late_source_or_target_change_is_rechecked(self):
        original_state = ws._state
        for mode in ("source", "target"):
            target = self.root / ("late-" + mode)
            def mutate(root, manifest, status, errors):
                result = original_state(root, manifest, status, errors)
                if status == "materializing":
                    if mode == "source":
                        (self.source / "dependencies/Com_dll/Example.dll").write_bytes(b"changed")
                    else:
                        self.write(target / "Com_dll/Example.dll", b"do not overwrite")
                return result
            with self.subTest(mode=mode), patch.object(ws, "_state", side_effect=mutate):
                if mode == "target":
                    (self.source / "dependencies/Com_dll/Example.dll").write_bytes(b"\x00runtime\xff")
                result = ws.create_workspace(self.manifest, target, apply=True)
                self.assertFalse(result["ok"])
            if mode == "target":
                self.assertEqual(b"do not overwrite", (target / "Com_dll/Example.dll").read_bytes())

    def test_exclusive_creation_race_never_truncates_late_file(self):
        original_open = Path.open
        raced = self.target / "Com_dll/Example.dll"
        def open_with_race(path, mode="r", *args, **kwargs):
            if path == raced and mode == "xb":
                with original_open(path, "wb") as handle:
                    handle.write(b"late existing content")
            return original_open(path, mode, *args, **kwargs)
        with patch.object(Path, "open", open_with_race):
            result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual("failed", result["state"]["status"])
        self.assertEqual(b"late existing content", raced.read_bytes())

    def test_cleanup_failure_is_reported_and_failed_state_is_saved(self):
        def corrupt(src, dst, length):
            dst.write(b"corrupt")
        with patch.object(ws.shutil, "copyfileobj", side_effect=corrupt), patch.object(Path, "unlink", side_effect=PermissionError("cannot clean up")):
            result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual({"materialize_failed", "cleanup_failed"}, {e["code"] for e in result["errors"]})
        self.assertEqual("failed", result["state"]["status"])

    def symlink(self, link, destination, directory=False):
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(destination, target_is_directory=directory)
        except OSError as exc:
            self.skipTest(f"Symlink unavailable: {exc}")

    def test_source_symlink_rejected_during_scan(self):
        self.symlink(self.source / "project/linked", self.source / "project/Project", True)
        with self.assertRaises(ws.WorkspaceError):
            ws.build_workspace_manifest(self.source)

    def test_source_parent_symlink_rejected_during_apply(self):
        real = self.root / "moved-project"
        (self.source / "project/Project").rename(real)
        self.symlink(self.source / "project/Project", real, True)
        self.assertFalse(self.apply()["ok"])
        self.assertFalse(self.target.exists())

    def test_target_parent_symlink_and_root_alias_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.symlink(self.target / "Project", outside, True)
        self.assertFalse(self.apply()["ok"])
        self.assertEqual([], list(outside.iterdir()))
        alias = self.root / "alias"
        self.symlink(alias, self.source, True)
        with self.assertRaises(ws.WorkspaceError):
            ws.create_workspace(self.manifest, alias / "new", apply=True)

    def test_verify_target_symlink_rejected(self):
        self.apply()
        path = self.target / "Project/Demo.xml"
        path.unlink()
        self.symlink(path, self.source / "project/Project/Demo.xml")
        self.assertFalse(ws.verify_workspace(self.target)["ok"])

    @unittest.skipUnless(os.name == "nt", "Windows junction contract")
    def test_windows_junction_rejected(self):
        outside = self.root / "junction-outside"
        outside.mkdir()
        self.target.mkdir()
        junction = self.target / "Project"
        process = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True)
        if process.returncode:
            self.skipTest("Cannot create junction on this filesystem")
        self.addCleanup(lambda: junction.rmdir() if junction.exists() else None)
        result = self.apply()
        self.assertFalse(result["ok"])
        self.assertEqual([], list(outside.iterdir()))

    def test_protected_bin_root_rejected_without_inspection(self):
        protected = Path("D:/vision_work/bin_win64") if os.name == "nt" else Path("/mnt/d/vision_work/bin_win64")
        with patch.object(Path, "lstat", side_effect=AssertionError("must not inspect protected tree")):
            with self.assertRaises(ws.WorkspaceError):
                ws.create_workspace(self.manifest, protected / "new", apply=True)
            with self.assertRaises(ws.WorkspaceError):
                ws.build_workspace_manifest(protected)

    def test_invalid_inputs(self):
        for kwargs in ({"categories": []}, {"categories": ["bogus"]}, {"categories": 1}, {"directories": {}},
                       {"inventory": {"schema_version": 1, "root": None, "files": []}},
                       {"inventory": {"schema_version": 99, "files": []}},
                       {"directories": {"bogus": self.source}}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ws.WorkspaceError):
                ws.build_workspace_manifest(**kwargs)
        with self.assertRaises(ws.WorkspaceError):
            ws.build_workspace_manifest(self.source, directories={"project": self.source})


if __name__ == "__main__":
    unittest.main()
