"""Native host lifecycle contracts (open/save/run/path), fully mocked."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli.config import RuntimeConfig
from vision_cli import xml_store as xs
from vision_cli.domains import project as project_dom
from vision_cli.domains import host as host_dom
from vision_cli.errors import ConflictError, RuntimeFailure, ValidationError


class NativeHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b" / "Project").mkdir(parents=True)
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b", project_dir=self.root / "p", state_dir=self.root / "s"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _native(self):
        return mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066")

    def test_native_state_maps_status_and_components(self) -> None:
        values = {"values": {
            "组件管理器.当前工程名称": "demo",
            "组件管理器.工作状态": "2",
            "组件管理器.工程界面的组件": "相机-1;检测器-2;",
        }}
        with self._native(), mock.patch("vision_cli.native_client.get_attr_values", return_value=values):
            res = host_dom.native_host_state(self.cfg)
        self.assertEqual(res.data["work_state"], "working")
        self.assertEqual(res.data["components"], ["相机-1", "检测器-2"])
        self.assertEqual(res.data["components_count"], 2)

    def test_native_open_verifies_readback(self) -> None:
        with (
            self._native(),
            mock.patch("vision_cli.native_client.set_attributes", return_value={"updated": {}, "failed": []}) as write,
            mock.patch("vision_cli.native_client.get_components", return_value=["检测器-1"]) as tree,
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": "demo"}},
            ),
        ):
            res = host_dom.native_open_project(self.cfg, "demo", timeout=1.0)
            self.assertEqual(write.call_args.args[1], {"组件管理器.当前工程名称": "demo.xml"})
            tree.return_value = []
            with self.assertRaisesRegex(RuntimeFailure, "组件树为空"):
                host_dom.native_open_project(self.cfg, "demo.xml", timeout=0.3)
        self.assertTrue(res.data["opened"])
        self.assertEqual(res.data["project"], "demo")

        with (
            self._native(),
            mock.patch("vision_cli.native_client.set_attributes", return_value={"updated": {}, "failed": []}),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": "other"}},
            ),
        ):
            with self.assertRaises(RuntimeFailure):
                host_dom.native_open_project(self.cfg, "demo", timeout=0.3)

    def test_2701_switch_rejected_before_write(self) -> None:
        base = host_dom.hc.RuntimeBase("native://127.0.0.1:18066", native_health={"runtime_version": "2.5.2701.0"})
        with (
            mock.patch.object(host_dom.hc, "discover_base", return_value=base),
            mock.patch("vision_cli.native_client.set_attributes") as write,
            mock.patch("vision_cli.native_client.get_attr_values",
                       return_value={"values": {"组件管理器.当前工程名称": "active.xml"}}),
            mock.patch("vision_cli.native_client.get_components", return_value=["检测器"]),
        ):
            with self.assertRaisesRegex(ConflictError, "冷启动"):
                host_dom.native_open_project(self.cfg, "other")
            self.assertTrue(host_dom.native_open_project(self.cfg, "active").data["opened"])
            write.assert_not_called()

    def test_relative_save_uses_bridge_working_directory(self) -> None:
        from vision_cli import native_client
        path = self.cfg.bin_dir / "Project" / "saved.xml"
        path.write_bytes(b"<project/>")
        with mock.patch.object(native_client, "run_bridge", return_value={"path": "Project/saved.xml"}):
            saved = native_client.save_project(self.cfg, "saved.xml")
        self.assertEqual(Path(saved["path"]), path)

    def test_gui_restart_blocks_busy_and_requires_independent_readback(self) -> None:
        from vision_cli import win_ui
        cfg = RuntimeConfig.load(bin_dir=self.cfg.bin_dir, project_dir=self.cfg.bin_dir / "Project",
                                 state_dir=self.cfg.state_dir)
        name, state = "组件管理器.当前工程名称", "组件管理器.工作状态"
        with (
            self._native(),
            mock.patch.object(host_dom, "_host_start_preflight"),
            mock.patch.object(win_ui, "running_processes", return_value=[mock.Mock(pid=12)]),
            mock.patch.object(host_dom.hc, "_native_listener_pid", return_value=12),
            mock.patch.object(win_ui, "_ensure_uipi_for_procs"),
            mock.patch.object(win_ui, "top_windows", return_value=[(22, "MVPlatform - a.xml", "Afx", True)]),
            mock.patch.object(win_ui, "stop_host") as stop,
            mock.patch.object(win_ui, "start_host", return_value={"load_method": "StartProject", "pid": 12}),
            mock.patch.object(host_dom.hc, "get_attributes") as attrs,
            mock.patch.object(host_dom.hc, "get_components") as tree,
        ):
            attrs.return_value = {name: "a.xml", state: "2"}
            with self.assertRaises(ConflictError):
                host_dom.host_open(cfg, "b", restart=True)
            stop.assert_not_called()
            attrs.side_effect = [{name: "a.xml", state: "1"}, {name: "b.xml", state: "1"}]
            tree.return_value = []
            with self.assertRaises(RuntimeFailure) as error:
                host_dom.host_open(cfg, "b", restart=True)
            self.assertEqual(error.exception.details["write_state"], "unknown")
            stop.assert_called_once_with(cfg, timeout=40.0, expected_pid=12)

    def test_native_save_uses_current_project_name(self) -> None:
        path = self.cfg.bin_dir / "Project" / "demo.xml"
        path.write_bytes(xs.ProjectDocument.blank(path).text.encode("utf-8"))
        with (
            self._native(),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": "demo"}},
            ),
            mock.patch(
                "vision_cli.native_client.save_project",
                return_value={"path": "Project\\demo.xml", "verified": True},
            ) as save,
        ):
            res = host_dom.native_save_project(self.cfg)
        self.assertTrue(save.call_args.args[1].endswith("demo.xml"))
        self.assertEqual(Path(res.data["path"]), (self.cfg.bin_dir / "Project" / "demo.xml").resolve())

    def test_native_save_missing_length_needs_separate_offline_commit(self) -> None:
        path = self.cfg.resolve_project_file("export")
        body = xs.ProjectDocument.blank(path).text.split("\r\n", 1)[1].encode("utf-8")
        path.write_bytes(body)
        with self._native(), mock.patch("vision_cli.native_client.save_project",
                                       return_value={"path": str(path), "verified": True}):
            with self.assertRaises(ValidationError) as error:
                host_dom.native_save_project(self.cfg, "export")
        self.assertEqual(error.exception.details["write_state"], "mismatch")
        plan = error.exception.details["repair_plan"]
        _, preview = project_dom._apply_sync_plan(self.cfg, "export", plan)
        self.assertFalse(preview["applied"])
        self.assertEqual(path.read_bytes(), body)
        with mock.patch.object(xs, "assert_no_holders", side_effect=ConflictError("busy")):
            with self.assertRaises(ConflictError):
                project_dom._apply_sync_plan(self.cfg, "export", plan, apply=True)
        self.assertEqual(path.read_bytes(), body)
        _, result = project_dom._apply_sync_plan(self.cfg, "export", plan, apply=True)
        self.assertTrue(result["validation"]["ok"])
        self.assertTrue(path.read_bytes().endswith(body))
        self.assertEqual((Path(result["backup_dir"]) / path.name).read_bytes(), body)
        with self.assertRaises(ValidationError):
            project_dom._apply_sync_plan(self.cfg, "export", plan, apply=True)

    def test_length_repair_rejects_truncated_export_without_touching_it(self) -> None:
        path = self.cfg.resolve_project_file("truncated")
        body = '<Component name="组件管理器" type="2">\r\n'.encode("utf-8")
        path.write_bytes(body)
        with self.assertRaises(ValidationError):
            project_dom._apply_sync_plan(self.cfg, "truncated", {"repair_verify_len": True}, apply=True)
        self.assertEqual(path.read_bytes(), body)

    def test_native_run_polls_until_expected_state(self) -> None:
        states = [{"values": {"组件管理器.工作状态": "1"}},
                  {"values": {"组件管理器.工作状态": "2"}}]
        with (
            self._native(),
            mock.patch("vision_cli.native_client.set_attributes", return_value={"updated": {}, "failed": []}),
            mock.patch("vision_cli.native_client.get_attr_values", side_effect=states),
        ):
            res = host_dom.native_run_project(self.cfg, start=True, timeout=2.0)
        self.assertTrue(res.data["started"])
        self.assertEqual(res.data["work_state"], "2")

        states_bad = [{"values": {"组件管理器.工作状态": "0"}}] * 5
        with (
            self._native(),
            mock.patch("vision_cli.native_client.set_attributes", return_value={"updated": {}, "failed": []}),
            mock.patch("vision_cli.native_client.get_attr_values", side_effect=states_bad),
        ):
            with self.assertRaises(RuntimeFailure):
                host_dom.native_run_project(self.cfg, start=True, timeout=0.2)

    def test_native_path_info_splits_three_nul_strings(self) -> None:
        with self._native(), mock.patch(
            "vision_cli.native_client.component_command",
            return_value={"output": "app\\0proj\\0sub\\0".replace("\\0", "\x00").encode("gbk")},
        ):
            res = host_dom.native_path_info(self.cfg)
        self.assertEqual(
            (res.data["app_dir"], res.data["project_dir"], res.data["sub_project_dir"]),
            ("app", "proj", "sub"),
        )


if __name__ == "__main__":
    unittest.main()
