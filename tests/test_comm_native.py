"""Native comm command contracts (PCP/IO/status), fully mocked."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli.config import RuntimeConfig
from vision_cli.domains import comm as comm_dom
from vision_cli.errors import RuntimeFailure, UsageError


class NativeCommTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "p").mkdir()
        (self.root / "s").mkdir()
        (self.root / "b").mkdir()
        self.cfg = RuntimeConfig.load(
            bin_dir=self.root / "b", project_dir=self.root / "p", state_dir=self.root / "s"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _host_patch(self):
        return mock.patch("vision_cli.host_client.discover_base", return_value="native://127.0.0.1:18066")

    def test_platform_list_and_attrs_parse_gbk_semicolon_lists(self) -> None:
        outputs = [{"output": "PLC1;PLC2;".encode("gbk"), "output_size": 10},
                   {"output": "地址;数据类型;".encode("gbk"), "output_size": 12}]
        with self._host_patch(), mock.patch(
            "vision_cli.native_client.component_command", side_effect=outputs
        ):
            listed = comm_dom.comm_platform_list(self.cfg, "TCP客户端通讯组件-1")
            attrs = comm_dom.comm_platform_attrs(self.cfg, "TCP客户端通讯组件-1", "PLC1")
        self.assertEqual(listed.data["names"], ["PLC1", "PLC2"])
        self.assertEqual(attrs.data["attributes"], ["地址", "数据类型"])
        self.assertEqual(attrs.data["platform"], "PLC1")

    def test_image_device_status_reads_first_byte(self) -> None:
        with self._host_patch(), mock.patch(
            "vision_cli.native_client.component_command",
            return_value={"output": b"\x01\x00", "output_size": 2},
        ):
            running = comm_dom.comm_image_device_status(self.cfg, "图像检测器-1")
        self.assertTrue(running.data["running"])
        with self._host_patch(), mock.patch(
            "vision_cli.native_client.component_command",
            return_value={"output": b"\x00", "output_size": 1},
        ):
            stopped = comm_dom.comm_image_device_status(self.cfg, "图像检测器-1")
        self.assertFalse(stopped.data["running"])

    def test_xml_set_preview_does_not_write_and_apply_verifies_readback(self) -> None:
        with self._host_patch(), mock.patch("vision_cli.native_client.component_command") as call:
            preview = comm_dom.comm_xml_set(self.cfg, "PCP平台接口组件-1", xml_text="<Root/>")
        self.assertFalse(preview.data["applied"])
        call.assert_not_called()

        with self._host_patch(), mock.patch(
            "vision_cli.native_client.component_command",
            side_effect=[
                {"output": "<Root/>".encode("gbk"), "output_size": 7},
                {"output": b"", "output_size": 0},
                {"output": "<Root/>".encode("gbk"), "output_size": 7},
            ],
        ) as call:
            applied = comm_dom.comm_xml_set(self.cfg, "PCP平台接口组件-1", xml_text="<Root/>", apply=True)
        self.assertTrue(applied.data["applied"])
        self.assertEqual(call.call_count, 3)

        with self._host_patch(), mock.patch(
            "vision_cli.native_client.component_command",
            side_effect=[
                {"output": b"<Old/>", "output_size": 6},
                {"output": b"", "output_size": 0},
                {"output": b"<Old/>", "output_size": 6},
            ],
        ):
            with self.assertRaises(RuntimeFailure):
                comm_dom.comm_xml_set(self.cfg, "PCP平台接口组件-1", xml_text="<New/>", apply=True)

    def test_xml_set_requires_one_source_and_native_host(self) -> None:
        with self._host_patch():
            with self.assertRaises(UsageError):
                comm_dom.comm_xml_set(self.cfg, "PCP-1")
        with mock.patch("vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"):
            with self.assertRaises(RuntimeFailure):
                comm_dom.comm_platform_list(self.cfg, "PCP-1")


if __name__ == "__main__":
    unittest.main()
