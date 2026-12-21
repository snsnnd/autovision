"""Default preflight/integrity gates: host start preflight, native schema freshness,
companion-file consistency, and cross-process project write locks.

These tests never start a real host or kernel; ``win_ui`` launch points are mocked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import catalog, xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import host as host_dom, project as project_dom  # noqa: E402
from vision_cli.errors import ConflictError, ValidationError  # noqa: E402

_BLANK_HEAD = '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'


def _make_env(tmp: Path) -> RuntimeConfig:
    bin_dir = tmp / "bin"
    proj_dir = bin_dir / "Project"
    state_dir = tmp / "state"
    com_dll_dir = bin_dir / "Com_dll"
    proj_dir.mkdir(parents=True)
    com_dll_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
    (bin_dir / "MVPlatform.cfg").write_text(
        "<MainConfig>\n  <StartProject><Val></Val></StartProject>\n</MainConfig>\n",
        encoding="utf-8",
    )
    for lib in ("BasePackage", "PowerCV", "TCCScript", "HKDriver"):
        (com_dll_dir / f"{lib}.dll").write_bytes(b"MZ")
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


def _write_blank_project(cfg: RuntimeConfig, name: str) -> Path:
    path = cfg.resolve_project_file(name)
    xs.ProjectDocument.blank(path).commit(apply=True, backup_root=cfg.backup_dir)
    return path


class HostStartPreflightTests(unittest.TestCase):
    def test_edge_diagnoses_canvas_errors_but_blocks_damaged_xml(self) -> None:
        from client.bridge import _edge_preflight

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            path = cfg.resolve_project_file("legacy")
            body = _BLANK_HEAD + xs._BLANK_MANAGER + (
                '<Component name="图像检测器-1" type="2"></Component>\r\n'
                '<Component name="颜色统计工具-1" type="2"></Component>\r\n'
            )
            path.write_bytes(xs.recalc_verify_len(body).encode("utf-8"))
            diagnostic = _edge_preflight(cfg, "legacy", diagnose=True)
            self.assertTrue(any("全局编号" in w for w in diagnostic["warnings"]))
            self.assertFalse(diagnostic["allow_empty"])
            self.assertTrue(_edge_preflight(cfg, "legacy", diagnose=False)["ok"])
            with self.assertRaises(ValidationError):
                host_dom._host_start_preflight(cfg, "legacy")
            path.write_bytes(path.read_bytes()[:-10])
            with self.assertRaises(ValidationError):
                _edge_preflight(cfg, "legacy", diagnose=False)

    def test_edge_empty_tree_exception_only_for_service_projects(self) -> None:
        from client.bridge import _empty_tree_expected

        service = xs._BLANK_MANAGER + '<Component name="WebApi服务-1" type="2"></Component>\r\n'
        self.assertTrue(_empty_tree_expected(service))
        self.assertFalse(_empty_tree_expected(service.replace("WebApi服务", "图像检测器")))

    def test_preflight_failure_prevents_launch_with_structured_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            _write_blank_project(cfg, "bad")
            (cfg.com_dll_dir / "BasePackage.dll").unlink()

            with mock.patch("vision_cli.win_ui.start_host") as start:
                with self.assertRaises(ValidationError) as ctx:
                    host_dom.host_start(cfg, project="bad")
                start.assert_not_called()

            details = ctx.exception.details
            self.assertEqual(details["stage"], "preflight")
            self.assertTrue(any("BasePackage" in item for item in details["missing_resources"]))
            self.assertIn("readiness", details)

    def test_preflight_success_is_included_in_data_and_dry_run_does_not_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            project = _write_blank_project(cfg, "demo")

            with mock.patch(
                "vision_cli.win_ui.start_host",
                return_value={"dry_run": True, "project": str(project)},
            ) as start:
                res = host_dom.host_start(cfg, project="demo", dry_run=True)

            start.assert_called_once()
            self.assertTrue(res.data["preflight"]["ok"])
            self.assertEqual(res.data["preflight"]["project"], str(project))
            self.assertEqual(res.data["preflight"]["missing_resources"], [])
            self.assertTrue(res.data["preflight"]["with_resources"])

    def test_preflight_allows_missing_virtual_camera_folder_as_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            body = (
                _BLANK_HEAD
                + xs._BLANK_MANAGER
                + '<Component name="虚拟相机设备-1" type="2">\r\n'
                + '<图像文件夹路径 type="6"><Val>missing_board_dir</Val></图像文件夹路径>\r\n'
                + "</Component>\r\n"
            )
            path = cfg.resolve_project_file("cam_missing")
            path.write_bytes(xs.recalc_verify_len(body).encode("utf-8"))
            with mock.patch(
                "vision_cli.win_ui.start_host",
                return_value={"dry_run": True, "project": str(path)},
            ) as start:
                res = host_dom.host_start(cfg, project="cam_missing", dry_run=True)
            start.assert_called_once()
            preflight = res.data["preflight"]
            self.assertTrue(preflight["ok"])
            self.assertEqual(preflight["missing_resources"], [])
            self.assertTrue(any("图像文件夹路径" in item for item in preflight["warnings"]))

    def test_skip_preflight_launches_despite_missing_resources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            _write_blank_project(cfg, "bad")
            (cfg.com_dll_dir / "BasePackage.dll").unlink()

            with mock.patch(
                "vision_cli.win_ui.start_host",
                return_value={"dry_run": True},
            ) as start:
                res = host_dom.host_start(cfg, project="bad", dry_run=True, skip_preflight=True)

            start.assert_called_once()
            self.assertTrue(res.data["preflight"]["skipped"])


class NativeSchemaFreshnessTests(unittest.TestCase):
    def _rec(self) -> dict:
        return {
            "name": "海康相机设备",
            "kind": "factory",
            "description": "",
            "library_dlls": {"HKDriver"},
            "projects": set(),
            "instances": set(),
            "props": {},
            "children": set(),
            "libs": {"HKDriver"},
            "templates": [],
            "ui_schema": None,
        }

    def _write_cache(self, cfg: RuntimeConfig) -> Path:
        path = catalog.native_cache_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 1, "schemas": {"海康相机设备": {"factory": "海康相机设备"}}}),
            encoding="utf-8",
        )
        return path

    def test_stale_cache_compared_to_dll_mtime_emits_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            cache_path = self._write_cache(cfg)
            old = time.time() - 3600
            os.utime(cache_path, (old, old))
            dll = cfg.com_dll_dir / "HKDriver.dll"
            os.utime(dll, None)

            with mock.patch.object(catalog, "scan_catalog", return_value={"海康相机设备": self._rec()}):
                shown = catalog.show_type(cfg, "海康相机设备")

            self.assertTrue(shown["schema_stale"])
            self.assertEqual(shown["schema_freshness"]["reason"], "dll_newer_than_cache")
            self.assertEqual(shown["schema_freshness"]["newest_dll"], "HKDriver.dll")
            self.assertIn("schema_warning", shown)
            self.assertIn("warnings", shown)
            # algo info consumes show_type, so compact detail must expose it too.
            compact = catalog.compact_type_detail(shown)
            self.assertTrue(compact["schema_stale"])
            self.assertIn("schema_warning", compact)

    def test_fresh_cache_has_no_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            dll = cfg.com_dll_dir / "HKDriver.dll"
            old = time.time() - 3600
            os.utime(dll, (old, old))
            cache_path = self._write_cache(cfg)
            os.utime(cache_path, None)

            with mock.patch.object(catalog, "scan_catalog", return_value={"海康相机设备": self._rec()}):
                shown = catalog.show_type(cfg, "海康相机设备")

            self.assertFalse(shown["schema_stale"])
            self.assertEqual(shown["schema_freshness"]["reason"], "fresh")
            self.assertNotIn("schema_warning", shown)


class CompanionConsistencyTests(unittest.TestCase):
    def _write_project(self, cfg: RuntimeConfig) -> Path:
        body = (
            _BLANK_HEAD
            + xs._BLANK_MANAGER
            + '<Component name="C语言脚本对象-1" type="2">'
            + '<组件源代码文件 type="6"><Val>missing_script.c</Val></组件源代码文件>'
            + "</Component>\r\n"
            + '<Component name="形状匹配工具-2" type="2">'
            + '<模板列表 type="1"><Val>Pt0-模板图像;</Val></模板列表>'
            + '<Pt0-模板图像 type="1"><Val>123</Val></Pt0-模板图像>'
            + '<界面文件 type="1"><Val>missing_page.ui</Val></界面文件>'
            + "</Component>\r\n"
        )
        path = cfg.resolve_project_file("CompProj")
        path.write_bytes(xs.recalc_verify_len(body).encode("utf-8"))
        return path

    def test_missing_c_mem_and_ui_companions_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            self._write_project(cfg)

            val = project_dom.project_validate(cfg, "CompProj", strict=True, with_resources=False)
            self.assertTrue(val.data["ok"], val.data["errors"])

            companion = val.data["companion"]
            by_kind = {(e["kind"], e["status"]) for e in companion["entries"]}
            self.assertIn(("c-source", "required-missing"), by_kind)
            self.assertIn(("template-mem", "warning-missing"), by_kind)
            self.assertIn(("ui-schema", "warning-missing"), by_kind)
            self.assertTrue(any("missing_script.c" in item for item in companion["missing"]))
            self.assertTrue(any("Pt0-模板图像" in item for item in companion["warnings"]))
            self.assertTrue(any("missing_page.ui" in item for item in companion["warnings"]))
            self.assertFalse(val.data["resources_ready"])
            self.assertTrue(any("missing_script.c" in item for item in val.data["missing_resources"]))

            full = project_dom.project_validate(cfg, "CompProj", strict=True, with_resources=True)
            self.assertFalse(full.data["ok"])
            self.assertEqual(full.returncode, 4)

    def test_companions_present_produce_no_missing_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            path = self._write_project(cfg)
            companion_dir = path.with_suffix("")
            companion_dir.mkdir(parents=True, exist_ok=True)
            (companion_dir / "missing_script.c").write_text("int main(){return 0;}\n", encoding="utf-8")
            (companion_dir / "形状匹配工具-2-Pt0-模板图像.mem").write_bytes(b"mem")
            (companion_dir / "missing_page.ui").write_text("<ui/>", encoding="utf-8")

            val = project_dom.project_validate(cfg, "CompProj", strict=True, with_resources=True)
            self.assertTrue(val.data["ok"], val.data["errors"])
            self.assertTrue(val.data["companion"]["ok"])
            self.assertEqual(val.data["companion"]["missing"], [])
            self.assertEqual(val.data["companion"]["warnings"], [])


class ProjectWriteLockTests(unittest.TestCase):
    def test_thread_contention_returns_conflict_and_releases_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "demo.xml"
            acquired = threading.Event()
            release = threading.Event()
            errors: list[BaseException] = []

            def holder() -> None:
                try:
                    with xs.project_write_lock(target, timeout=1.0):
                        acquired.set()
                        release.wait(3.0)
                except BaseException as exc:  # pragma: no cover - defensive
                    errors.append(exc)

            thread = threading.Thread(target=holder)
            thread.start()
            try:
                self.assertTrue(acquired.wait(2.0))
                with self.assertRaises(ConflictError):
                    with xs.project_write_lock(target, timeout=0.2):
                        self.fail("contended lock unexpectedly acquired")
            finally:
                release.set()
                thread.join(3.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

            # Lock must be reusable after the holder exits.
            with xs.project_write_lock(target, timeout=1.0) as lock_path:
                self.assertTrue(Path(lock_path).is_file())

    def test_lock_is_shared_across_state_dirs(self) -> None:
        """Two backups roots must still contend: the lock key is the project."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "demo.xml"
            acquired = threading.Event()
            release = threading.Event()

            def holder() -> None:
                with xs.project_write_lock(target, timeout=1.0):
                    acquired.set()
                    release.wait(3.0)

            thread = threading.Thread(target=holder)
            thread.start()
            try:
                self.assertTrue(acquired.wait(2.0))
                with self.assertRaises(ConflictError):
                    with xs.project_write_lock(target, timeout=0.2):
                        self.fail("a second state dir must not get its own lock")
            finally:
                release.set()
                thread.join(3.0)
            self.assertFalse(thread.is_alive())

    def test_cross_process_contention_returns_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "demo.xml"
            code = (
                "import sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(HARNESS_ROOT)!r})\n"
                "from vision_cli import xml_store as xs\n"
                "from vision_cli.errors import ConflictError\n"
                f"target = Path({str(target)!r})\n"
                "try:\n"
                "    with xs.project_write_lock(target, timeout=0.3):\n"
                "        print('acquired')\n"
                "except ConflictError:\n"
                "    print('conflict')\n"
            )
            with xs.project_write_lock(target, timeout=1.0):
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(HARNESS_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "conflict")


if __name__ == "__main__":
    unittest.main()
