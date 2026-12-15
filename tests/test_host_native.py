"""Native host lifecycle contracts (open/save/run/path), fully mocked."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli.config import RuntimeConfig
from vision_cli.domains import host as host_dom
from vision_cli.errors import RuntimeFailure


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
            mock.patch("vision_cli.native_client.set_attributes", return_value={"updated": {}, "failed": []}),
            mock.patch(
                "vision_cli.native_client.get_attr_values",
                return_value={"values": {"组件管理器.当前工程名称": "demo"}},
            ),
        ):
            res = host_dom.native_open_project(self.cfg, "demo", timeout=1.0)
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

    def test_native_save_uses_current_project_name(self) -> None:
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
