from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from vision_cli import env_snapshot


def _write(root: Path, rel_path: str, data: bytes = b"data") -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_tree(root: Path) -> None:
    # project
    _write(root, "Project/Locator03.xml", b"<project/>")
    _write(root, "Project/Locator03/main.py", b"print(1)")
    _write(root, "Project/Locator03/1.sub", b"sub")
    _write(root, "Project/Locator03/快速轮廓查找-20-Pt0.mem", b"mem")
    _write(root, "Project/Locator03/ui/index.html", b"<html/>")
    _write(root, "Project/Locator03/ui_sync.log", b"log")
    # backup below Project must still be evidence
    _write(root, "Project/BackupProject/BK20261120/Locator03.xml", b"<old/>")
    # dependencies: directories and name prefixes
    _write(root, "Com_dll/BasePackage.dll", b"dll")
    _write(root, "Com_depend/PWIPL.dll", b"dll")
    _write(root, "UITemplate/ui.html", b"<html/>")
    _write(root, "tcc/include/tcclib.h", b"#define X")
    _write(root, "pyLib/MVP_Base.py", b"# py")
    _write(root, "LocatorWrap/wrap.dll", b"dll")
    _write(root, "QtCore4.dll", b"qz")
    _write(root, "python27.dll", b"py")
    _write(root, "lua51.dll", b"lua")
    _write(root, "qtlua.dll", b"lua")
    _write(root, "opencv_core244.dll", b"cv")
    _write(root, "libtcc.dll", b"tcc")
    _write(root, "SciLexer.dll", b"sc")
    _write(root, "MVPlatform.exe", b"exe")
    _write(root, "MVP_QApp.exe", b"exe")
    # explicit MVP_QApp* wins over *.cfg
    _write(root, "MVP_QApp.cfg", b"cfg")
    _write(root, "QAppSimulator.exe", b"exe")
    _write(root, "PCPlatform.exe", b"exe")
    _write(root, "MVP_Help.chm", b"chm")
    # machine_config
    _write(root, "MVPlatform.cfg", b"cfg")
    _write(root, "HikPara.xml", b"<para/>")
    _write(root, "ConfigRulePCP.xml", b"<rule/>")
    _write(root, "HW_Response.bin", b"bin")
    _write(root, "CamData.map", b"map")
    _write(root, "storage-1", b"storage")
    _write(root, "anchoring-0", b"anchor")
    _write(root, "UserImages.bmp", b"bmp")
    _write(root, "Microsoft.DTfW.DHL.manifest", b"manifest")
    _write(root, "LIC/license.dat", b"lic")
    # evidence
    _write(root, "Log/20261021.log", b"log")
    _write(root, "Crash/a.dmp", b"dmp")
    _write(root, "BackupProject/BK/x.xml", b"<x/>")
    _write(root, "Project.rar", b"rar")
    # unknown
    _write(root, "aaa.jpg", b"jpg")
    _write(root, "dbghelp.dll", b"dll")
    _write(root, "MVP_Simple.exe", b"exe")
    _write(root, "notes.txt", b"txt")


class BuildInventoryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_windows_junction_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "environment"
            outside = Path(td) / "outside"
            root.mkdir()
            outside.mkdir()
            _write(outside, "private.cfg", b"DO-NOT-READ")
            junction = root / "linked"
            result = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            try:
                inventory = env_snapshot.build_inventory(root)
                self.assertEqual(inventory["files"], [])
                self.assertEqual(inventory["warnings"][0]["path"], "linked")
                self.assertEqual(inventory["warnings"][0]["code"], "reparse_point_skipped")
                self.assertEqual((outside / "private.cfg").read_bytes(), b"DO-NOT-READ")
            finally:
                junction.rmdir()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "mvp"
        _make_tree(self.root)
        self.inventory = env_snapshot.build_inventory(self.root)
        self.by_path = {item["path"]: item for item in self.inventory["files"]}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_schema_and_totals(self) -> None:
        inventory = self.inventory
        self.assertEqual(inventory["schema_version"], env_snapshot.SCHEMA_VERSION)
        self.assertEqual(inventory["totals"]["file_count"], len(inventory["files"]))
        self.assertEqual(
            inventory["totals"]["total_size"],
            sum(item["size"] for item in inventory["files"]),
        )
        self.assertEqual(inventory["totals"]["warning_count"], 0)
        self.assertEqual(set(inventory["categories"]), set(env_snapshot.CATEGORIES))

    def test_explicit_classification(self) -> None:
        expected = {
            "Project/Locator03.xml": "project",
            "Project/Locator03/main.py": "project",
            "Project/Locator03/1.sub": "project",
            "Project/Locator03/快速轮廓查找-20-Pt0.mem": "project",
            "Project/Locator03/ui/index.html": "project",
            "Project/Locator03/ui_sync.log": "evidence",
            "Project/BackupProject/BK20261120/Locator03.xml": "evidence",
            "Com_dll/BasePackage.dll": "dependencies",
            "Com_depend/PWIPL.dll": "dependencies",
            "UITemplate/ui.html": "dependencies",
            "tcc/include/tcclib.h": "dependencies",
            "pyLib/MVP_Base.py": "dependencies",
            "LocatorWrap/wrap.dll": "dependencies",
            "QtCore4.dll": "dependencies",
            "python27.dll": "dependencies",
            "lua51.dll": "dependencies",
            "qtlua.dll": "dependencies",
            "opencv_core244.dll": "dependencies",
            "libtcc.dll": "dependencies",
            "SciLexer.dll": "dependencies",
            "MVPlatform.exe": "dependencies",
            "MVP_QApp.exe": "dependencies",
            "MVP_QApp.cfg": "dependencies",
            "QAppSimulator.exe": "dependencies",
            "PCPlatform.exe": "dependencies",
            "MVP_Help.chm": "dependencies",
            "MVPlatform.cfg": "machine_config",
            "HikPara.xml": "machine_config",
            "ConfigRulePCP.xml": "machine_config",
            "HW_Response.bin": "machine_config",
            "CamData.map": "machine_config",
            "storage-1": "machine_config",
            "anchoring-0": "machine_config",
            "UserImages.bmp": "machine_config",
            "Microsoft.DTfW.DHL.manifest": "machine_config",
            "LIC/license.dat": "machine_config",
            "Log/20261021.log": "evidence",
            "Crash/a.dmp": "evidence",
            "BackupProject/BK/x.xml": "evidence",
            "Project.rar": "evidence",
            "aaa.jpg": "unknown",
            "dbghelp.dll": "dependencies",
            "MVP_Simple.exe": "dependencies",
            "notes.txt": "unknown",
        }
        for path, category in expected.items():
            self.assertIn(path, self.by_path, path)
            self.assertEqual(self.by_path[path]["category"], category, path)
            self.assertTrue(self.by_path[path]["reason"], path)

    def test_runtime_roles_separate_core_from_dependencies(self) -> None:
        self.assertEqual(self.by_path["MVPlatform.exe"]["runtime_role"], "runtime")
        self.assertEqual(self.by_path["MVPlatform.cfg"]["runtime_role"], "runtime")
        self.assertEqual(self.by_path["Com_dll/BasePackage.dll"]["runtime_role"], "dependencies")
        self.assertEqual(self.by_path["Com_depend/PWIPL.dll"]["runtime_role"], "dependencies")
        self.assertEqual(self.by_path["aaa.jpg"]["runtime_role"], "unknown")
        self.assertEqual(
            self.inventory["runtime_roles"]["runtime"]["file_count"], 5
        )

    def test_runtime_role_override_is_explicit_and_auditable(self) -> None:
        inventory = env_snapshot.build_inventory(
            self.root,
            role_overrides={"aaa.jpg": "dependencies"},
        )
        record = {item["path"]: item for item in inventory["files"]}["aaa.jpg"]
        self.assertEqual(record["runtime_role"], "dependencies")
        self.assertEqual(record["runtime_role_reason"], "显式规则")

    def test_sha256_is_stable(self) -> None:
        record = self.by_path["Project/Locator03.xml"]
        self.assertEqual(record["hash_status"], "hashed")
        self.assertEqual(
            record["sha256"], hashlib.sha256(b"<project/>").hexdigest()
        )

    def test_hash_disabled(self) -> None:
        inventory = env_snapshot.build_inventory(self.root, hash_files=False)
        self.assertEqual(inventory["totals"]["hashed_count"], 0)
        for item in inventory["files"]:
            self.assertIsNone(item["sha256"])
            self.assertEqual(item["hash_status"], "disabled")

    def test_max_hash_bytes_skips_large_files(self) -> None:
        root = Path(self._tmp.name) / "sizes"
        _write(root, "small.txt", b"abc")
        _write(root, "large.txt", b"0123456789")
        inventory = env_snapshot.build_inventory(root, max_hash_bytes=5)
        by_path = {item["path"]: item for item in inventory["files"]}
        self.assertEqual(by_path["small.txt"]["hash_status"], "hashed")
        self.assertEqual(by_path["large.txt"]["hash_status"], "skipped_size")
        self.assertIsNone(by_path["large.txt"]["sha256"])
        self.assertEqual(inventory["totals"]["hash_skipped_count"], 1)


class PlanRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "mvp"
        _make_tree(self.root)
        self.inventory = env_snapshot.build_inventory(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_plan_excludes_evidence_and_unknown(self) -> None:
        plan = env_snapshot.plan_restore(self.inventory)
        self.assertEqual(
            plan["categories"], list(env_snapshot.DEFAULT_RESTORE_CATEGORIES)
        )
        selected_paths = {item["path"] for item in plan["selected_files"]}
        self.assertIn("Project/Locator03.xml", selected_paths)
        self.assertIn("Com_dll/BasePackage.dll", selected_paths)
        self.assertIn("CamData.map", selected_paths)
        self.assertNotIn("Log/20261021.log", selected_paths)
        self.assertNotIn("Project.rar", selected_paths)
        self.assertNotIn("aaa.jpg", selected_paths)

        self.assertEqual(plan["totals"]["selected_file_count"], len(plan["selected_files"]))
        self.assertEqual(
            plan["totals"]["selected_total_size"],
            sum(item["size"] for item in plan["selected_files"]),
        )
        self.assertEqual(plan["totals"]["unknown_file_count"], 2)
        self.assertEqual(
            plan["excluded_by_category"]["evidence"]["file_count"],
            sum(
                1
                for item in self.inventory["files"]
                if item["category"] == "evidence"
            ),
        )

    def test_categories_filter(self) -> None:
        plan = env_snapshot.plan_restore(self.inventory, categories=["project"])
        categories = {item["category"] for item in plan["selected_files"]}
        self.assertEqual(categories, {"project"})
        self.assertEqual(plan["by_category"]["dependencies"]["file_count"], 21)

    def test_unknown_are_reported(self) -> None:
        plan = env_snapshot.plan_restore(self.inventory)
        unknown_paths = {item["path"] for item in plan["unknown"]}
        self.assertEqual(unknown_paths, {"aaa.jpg", "notes.txt"})

    def test_invalid_category_rejected(self) -> None:
        with self.assertRaises(env_snapshot.InventoryError):
            env_snapshot.plan_restore(self.inventory, categories=["runtime"])


class RestoreInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "mvp"
        _make_tree(self.root)
        self.inventory = env_snapshot.build_inventory(self.root)
        self.target = self.base / "restore"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_does_not_write(self) -> None:
        result = env_snapshot.restore_inventory(
            self.root, self.inventory, self.target, categories=["project"]
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(self.target.exists())
        self.assertEqual(result["totals"]["copied_count"], 0)
        self.assertGreater(result["totals"]["would_copy_count"], 0)
        self.assertTrue(result["would_copy"])
        for item in result["would_copy"]:
            self.assertTrue(item["verified"])

    def test_actual_restore_copies_selected_only(self) -> None:
        result = env_snapshot.restore_inventory(
            self.root,
            self.inventory,
            self.target,
            categories=["project"],
            dry_run=False,
        )
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["totals"]["error_count"], 0)
        self.assertGreater(result["totals"]["copied_count"], 0)

        self.assertEqual(
            (self.target / "Project/Locator03.xml").read_bytes(), b"<project/>"
        )
        self.assertTrue((self.target / "Project/Locator03/main.py").is_file())
        # Source is untouched.
        self.assertTrue((self.root / "Project/Locator03.xml").is_file())
        # Evidence and unknown are not copied.
        self.assertFalse((self.target / "Log").exists())
        self.assertFalse((self.target / "aaa.jpg").exists())

    def test_hash_mismatch_blocks_copy(self) -> None:
        tampered = {
            key: value for key, value in self.inventory.items()
        }
        tampered["files"] = [dict(item) for item in self.inventory["files"]]
        for item in tampered["files"]:
            if item["path"] == "Project/Locator03.xml":
                item["sha256"] = "0" * 64

        result = env_snapshot.restore_inventory(
            self.root,
            tampered,
            self.target,
            categories=["project"],
            dry_run=False,
        )
        errors = {item["path"]: item["error"] for item in result["errors"]}
        self.assertEqual(errors["Project/Locator03.xml"], "hash_mismatch")
        self.assertFalse((self.target / "Project/Locator03.xml").exists())
        self.assertTrue((self.root / "Project/Locator03.xml").is_file())

    def test_path_traversal_and_absolute_paths_rejected(self) -> None:
        tampered = {
            "schema_version": env_snapshot.SCHEMA_VERSION,
            "files": [
                {
                    "path": "../escape.txt",
                    "size": 1,
                    "sha256": None,
                    "category": "project",
                    "reason": "test",
                    "hash_status": "disabled",
                },
                {
                    "path": "C:/Windows/evil.txt",
                    "size": 1,
                    "sha256": None,
                    "category": "project",
                    "reason": "test",
                    "hash_status": "disabled",
                },
            ],
        }

        result = env_snapshot.restore_inventory(
            self.root,
            tampered,
            self.target,
            categories=["project"],
            dry_run=False,
            verify_hashes=False,
        )
        error_paths = {item["path"]: item["error"] for item in result["errors"]}
        self.assertEqual(error_paths["../escape.txt"], "path_traversal")
        self.assertEqual(error_paths["C:/Windows/evil.txt"], "path_traversal")
        self.assertFalse((self.base / "escape.txt").exists())
        self.assertFalse(self.target.exists())

    def test_existing_different_target_is_not_overwritten(self) -> None:
        first = env_snapshot.restore_inventory(
            self.root,
            self.inventory,
            self.target,
            categories=["project"],
            dry_run=False,
        )
        self.assertEqual(first["totals"]["error_count"], 0)

        destination = self.target / "Project/Locator03.xml"
        destination.write_bytes(b"tampered")

        second = env_snapshot.restore_inventory(
            self.root,
            self.inventory,
            self.target,
            categories=["project"],
            dry_run=False,
            verify_hashes=False,
        )
        errors = {item["path"]: item["error"] for item in second["errors"]}
        self.assertEqual(errors["Project/Locator03.xml"], "target_exists")
        self.assertEqual(destination.read_bytes(), b"tampered")
        self.assertTrue((self.root / "Project/Locator03.xml").is_file())

    def test_target_cannot_overlap_source(self) -> None:
        with self.assertRaises(env_snapshot.InventoryError):
            env_snapshot.restore_inventory(
                self.root, self.inventory, self.root / "out"
            )

    def test_missing_source_is_reported(self) -> None:
        (self.root / "Project/Locator03.xml").unlink()
        result = env_snapshot.restore_inventory(
            self.root,
            self.inventory,
            self.target,
            categories=["project"],
            dry_run=False,
        )
        errors = {item["path"]: item["error"] for item in result["errors"]}
        self.assertEqual(errors["Project/Locator03.xml"], "missing_source")


class SymlinkTests(unittest.TestCase):
    def test_symlink_is_skipped_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mvp"
            _write(root, "real.txt", b"real")
            link = root / "link.txt"
            try:
                os.symlink(root / "real.txt", link)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink not supported: {exc}")

            inventory = env_snapshot.build_inventory(root)
            codes = {item["code"] for item in inventory["warnings"]}
            self.assertIn("symlink_skipped", codes)
            self.assertNotIn("link.txt", {item["path"] for item in inventory["files"]})

            # Even if a crafted inventory names the symlink, restore rejects it.
            crafted = {
                "schema_version": env_snapshot.SCHEMA_VERSION,
                "files": [
                    {
                        "path": "link.txt",
                        "size": 4,
                        "sha256": hashlib.sha256(b"real").hexdigest(),
                        "category": "project",
                        "reason": "test",
                    }
                ],
            }
            target = Path(tmp) / "out"
            result = env_snapshot.restore_inventory(
                root, crafted, target, categories=["project"], dry_run=False
            )
            errors = {item["path"]: item["error"] for item in result["errors"]}
            self.assertEqual(errors["link.txt"], "source_symlink")
            self.assertFalse(target.exists())


class ClassificationRegressionTests(unittest.TestCase):
    def test_runtime_files_previously_unknown_are_dependencies(self) -> None:
        expected = {
            "dbghelp.dll": "dependencies",
            "vld_x86.dll": "dependencies",
            "libhcv.tdk": "dependencies",
            "libid_FlexRelease_x86.dll": "dependencies",
            "wusbcam.dll": "dependencies",
            "MVP_Simple.exe": "dependencies",
            "MVP_Simple.cfg": "dependencies",
        }
        for path, category in expected.items():
            with self.subTest(path=path):
                self.assertEqual(env_snapshot.classify_relative_path(path)[0], category)


if __name__ == "__main__":
    unittest.main()
