"""Offline topology trace tests (Phase 7): never guess between camera sources."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from vision_cli.config import RuntimeConfig
from vision_cli.domains import route as rd

_SINGLE = '''<Component name="图像检测器-1" type="2">
<图像处理对象列表 type="1"><Val>斑点分析工具-9;</Val></图像处理对象列表>
<Component name="图像接收槽" type="3"><接收槽位列表 type="1"><Val></Val></接收槽位列表></Component>
</Component>
<Component name="虚拟相机设备-1" type="2">
<发送帧数 type="1"><Val>0</Val></发送帧数>
<Component name="图像发送槽" type="4"><接收槽位列表 type="1"><Val>图像检测器-1:图像接收槽;</Val></接收槽位列表></Component>
</Component>
'''

_AMBIGUOUS = '''<Component name="图像检测器-1" type="2">
<图像处理对象列表 type="1"><Val>斑点分析工具-9;</Val></图像处理对象列表>
<Component name="图像接收槽1" type="3"><接收槽位列表 type="1"><Val></Val></接收槽位列表></Component>
<Component name="图像接收槽2" type="3"><接收槽位列表 type="1"><Val></Val></接收槽位列表></Component>
</Component>
<Component name="虚拟相机设备-1" type="2">
<发送帧数 type="1"><Val>0</Val></发送帧数>
<Component name="图像发送槽" type="4"><接收槽位列表 type="1"><Val>图像检测器-1:图像接收槽1;</Val></接收槽位列表></Component>
</Component>
<Component name="虚拟相机设备-2" type="2">
<发送帧数 type="1"><Val>0</Val></发送帧数>
<Component name="图像发送槽" type="4"><接收槽位列表 type="1"><Val>图像检测器-1:图像接收槽2;</Val></接收槽位列表></Component>
</Component>
'''


class TopologyTraceTests(unittest.TestCase):
    def _cfg(self, root: Path, xml: str) -> RuntimeConfig:
        (root / "p").mkdir()
        (root / "s").mkdir()
        (root / "p" / "proj.xml").write_text(xml, encoding="utf-8")
        return RuntimeConfig.load(bin_dir=root / "b", project_dir=root / "p", state_dir=root / "s")

    def test_single_camera_trace_follows_slots_not_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td), _SINGLE)
            res = rd.trace_image_source(cfg, "proj", algo="斑点分析工具-9")
            self.assertFalse(res.data["ambiguous"])
            self.assertEqual(res.data["detector"], "图像检测器-1")
            self.assertEqual(len(res.data["sources"]), 1)
            source = res.data["sources"][0]
            self.assertEqual(source["component"], "虚拟相机设备-1")
            self.assertEqual(source["slot"], "图像发送槽")
            self.assertEqual(source["counter"], "虚拟相机设备-1.发送帧数")
            self.assertEqual(source["confidence"], "topology")
            self.assertTrue(any(
                e["source"].endswith("图像发送槽") and e["target"].endswith("图像接收槽")
                for e in res.data["path"]
            ))

    def test_multiple_sources_are_reported_as_ambiguity_without_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td), _AMBIGUOUS)
            res = rd.trace_image_source(cfg, "proj", algo="斑点分析工具-9")
            self.assertTrue(res.data["ambiguous"])
            self.assertEqual(res.data["reason"], "ambiguous_multiple_image_sources")
            self.assertEqual(res.data["sources"], [])
            self.assertEqual(
                sorted(c["component"] for c in res.data["candidates"]),
                ["虚拟相机设备-1", "虚拟相机设备-2"],
            )

    def test_project_info_compact_keeps_counts_not_full_routes(self) -> None:
        from vision_cli import xml_store as xs
        from vision_cli.domains import project as proj_dom

        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td), _SINGLE)
            xs.ProjectDocument.blank(cfg.resolve_project_file("info_proj")).commit(
                apply=True, backup_root=Path(td) / "bak"
            )
            full = proj_dom.project_info(cfg, "info_proj")
            compact = proj_dom.project_info(cfg, "info_proj", compact=True)
        self.assertIn("routes", full.data)
        self.assertIn("factories", full.data)
        self.assertNotIn("routes", compact.data)
        self.assertNotIn("factories", compact.data)
        self.assertIn("route_count", compact.data)
        self.assertIn("factory_count", compact.data)
        self.assertEqual(compact.data["name"], "info_proj")

    def test_unknown_algo_reports_no_detector(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(Path(td), _SINGLE)
            res = rd.trace_image_source(cfg, "proj", algo="不存在的工具-1")
            self.assertIsNone(res.data["detector"])
            self.assertEqual(res.data["reason"], "detector_not_found")
            self.assertEqual(res.data["sources"], [])


if __name__ == "__main__":
    unittest.main()
