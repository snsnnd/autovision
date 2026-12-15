"""Tests for built-in camera/detector scaffolds and MVS para XML probing.

No real camera or MVS runtime is required: ``vision_cli.mvs_client.MvsSdk`` is
replaced with a small fake exposing the subset used by ``cam para-check``.
"""

from __future__ import annotations

import codecs
import ctypes
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import component_templates as ct  # noqa: E402
from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import cam as cam_dom  # noqa: E402
from vision_cli.domains import comp as comp_dom  # noqa: E402
from vision_cli.domains import project as proj_dom  # noqa: E402
from vision_cli.domains import route as route_dom  # noqa: E402
from vision_cli.errors import UsageError, ValidationError  # noqa: E402

_PARA_XML = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    "<!-- 相机参数映射：相机去抖 不在此文件中 -->\n"
    "<AttributeMap>\n"
    '\t<曝光时间 type="float" NodeName="ExposureTime" ReadOnly="false" Output="false"/>\n'
    '\t<相机去抖 type="float" NodeName="LineDebouncerTimeAbs" ReadOnly="false" Output="false"/>\n'
    '\t<触发模式 type="enum" NodeName="TriggerMode" ReadOnly="false" Output="false" '
    'EnumList="0-Off;1-On;"/>\n'
    "</AttributeMap>\n"
)


def _make_env(root: Path) -> RuntimeConfig:
    bin_dir = root / "bin"
    proj_dir = bin_dir / "Project"
    com_dir = bin_dir / "Com_Dll"
    state_dir = root / "state"
    for folder in (bin_dir, proj_dir, com_dir, state_dir):
        folder.mkdir(parents=True, exist_ok=True)
    (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


class _FakeDll:
    """Fake MVS DLL: ExposureTime/TriggerMode readable, LineDebouncerTimeAbs unsupported."""

    def __init__(self, open_ret: int = 0) -> None:
        self.open_ret = open_ret
        self.open_calls = 0

    def MV_CC_CreateHandle(self, handle_ref: object, info_ref: object) -> int:
        return 0

    def MV_CC_OpenDevice(self, handle: object, mode: int, timeout: int) -> int:
        self.open_calls += 1
        return self.open_ret

    def MV_CC_CloseDevice(self, handle: object) -> int:
        return 0

    def MV_CC_DestroyHandle(self, handle: object) -> int:
        return 0

    def MV_CC_GetFloatValue(self, handle: object, node: bytes, out: object) -> int:
        if node == b"LineDebouncerTimeAbs":
            return 0x80000006
        out._obj.fCurValue = 12.5  # type: ignore[attr-defined]
        return 0

    def MV_CC_GetEnumValue(self, handle: object, node: bytes, out: object) -> int:
        out._obj.nCurValue = 1  # type: ignore[attr-defined]
        return 0


class _FakeSdk:
    def __init__(self, *, open_ret: int = 0) -> None:
        self.dll = _FakeDll(open_ret=open_ret)
        self.force_calls: list[tuple[str, bool]] = []
        self.name_calls: list[str] = []
        self.row: dict[str, object] = {
            "index": 0,
            "mac": "AA:BB:CC:DD:EE:01",
            "ip": "192.168.1.21",
            "mask": "255.255.255.0",
            "gateway": "0.0.0.0",
            "host_ip": "192.168.1.10",
            "same_subnet": True,
            "ip_cfg": "static",
            "manufacturer": "Dahua",
            "model": "A5501MG20",
            "version": "1.0",
            "serial": "SN001",
            "user_name": "CCD2",
        }

    def __enter__(self) -> "_FakeSdk":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def enum_gige(self) -> list[tuple[object, dict[str, object]]]:
        return [(ctypes.c_int(0), self.row)]

    def force_ip(
        self, info: object, ip: str, mask: str, gateway: str, *, persist_static: bool
    ) -> None:
        self.force_calls.append((ip, persist_static))
        self.row["ip"] = ip
        self.row["ip_cfg"] = "static" if persist_static else self.row["ip_cfg"]

    def set_user_name(self, info: object, name: str) -> str:
        self.name_calls.append(name)
        self.row["user_name"] = name
        return name


class CameraScaffoldTests(unittest.TestCase):
    def test_project_new_camera_detector_scaffold_strict_and_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
                res = proj_dom.project_new(
                    cfg,
                    "cam_demo",
                    with_camera="dahua",
                    with_detector=True,
                    camera_name="CCD2",
                    apply=True,
                )
            self.assertTrue(res.data["applied"])
            text = xs.read_text(cfg.project_dir / "cam_demo.xml")
            report = xs.validate_text(text, strict=True)
            self.assertTrue(report.ok, report.errors)

            comps = xs.top_component_map(text)
            # Global numbering is unique across every component type.
            for number, owners in xs.number_owners(text).items():
                self.assertEqual(len(set(owners)), 1, (number, owners))
            self.assertEqual(xs.next_free_id(text), 5)

            camera = comps["通用相机组件-1"]
            own = xs.own_text(camera)
            self.assertEqual(xs.get_prop(own, "选择相机设备"), "CCD2")
            self.assertEqual(xs.get_prop(own, "参数描述文件"), "DahuaPara.xml")
            self.assertEqual(xs.get_prop(own, "连接相机"), "false")
            slots = dict(xs.child_blocks(camera))
            self.assertIn("图像发送槽", slots)
            self.assertIn("软触发接收槽", slots)
            self.assertEqual(xs.get_list(xs.own_text(slots["图像发送槽"]), "接收槽位列表"),
                             ["图像检测器-2:图像接收槽"])

            libs = xs.get_list(comps["组件管理器"], "已使用的库文件")
            self.assertIn("HKDriver", libs)
            self.assertIn("DHDriver", libs)

            check = route_dom.route_check(cfg, "cam_demo")
            self.assertTrue(check.data["ok"], check.data["errors"])
            routing = route_dom.route_list(cfg, "cam_demo")
            sources = [r for r in routing.data["routes"] if r["source"] == "通用相机组件-1:图像发送槽"]
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0]["targets"], ["图像检测器-2:图像接收槽"])
            self.assertEqual(len(routing.data["lines"]), 1)
            self.assertEqual(routing.data["lines"][0]["slot_type"], "1")

    def test_project_new_preview_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            res = proj_dom.project_new(
                cfg, "preview_cam", with_camera="hik", with_detector=True, apply=False
            )
            self.assertFalse(res.data["applied"])
            self.assertFalse((cfg.project_dir / "preview_cam.xml").exists())
            self.assertTrue(any("相机脚手架" in action for action in res.data["actions"]))
            self.assertTrue(res.data["validation"]["ok"])

    def test_comp_add_blank_without_donor_and_numbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            # No donor/template project exists at all.
            with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
                proj_dom.project_new(cfg, "blank_demo", apply=True)
                first = comp_dom.comp_add(cfg, "blank_demo", ct.CAMERA_TYPE, blank=True, apply=True)
                second = comp_dom.comp_add(cfg, "blank_demo", ct.CAMERA_TYPE, blank=True, apply=True)
                detector = comp_dom.comp_add(cfg, "blank_demo", ct.DETECTOR_TYPE, blank=True, apply=True)
            self.assertTrue(first.data["applied"])
            self.assertEqual(first.data["added"], "通用相机组件-1")
            self.assertEqual(second.data["added"], "通用相机组件-2")
            self.assertEqual(detector.data["added"], "图像检测器-3")

            text = xs.read_text(cfg.project_dir / "blank_demo.xml")
            report = xs.validate_text(text, strict=True)
            self.assertTrue(report.ok, report.errors)
            comps = xs.top_component_map(text)
            for name in ("通用相机组件-1", "通用相机组件-2", "图像检测器-3"):
                self.assertIn(name, comps)
            cam_slots = dict(xs.child_blocks(comps["通用相机组件-1"]))
            self.assertIn("图像发送槽", cam_slots)
            self.assertIn("软触发接收槽", cam_slots)
            # Blank camera defaults: no binding, no para file.
            own = xs.own_text(comps["通用相机组件-1"])
            self.assertEqual(xs.get_prop(own, "选择相机设备"), "")
            self.assertEqual(xs.get_prop(own, "参数描述文件"), "")
            self.assertEqual(xs.get_prop(own, "连接相机"), "false")

            with self.assertRaises(UsageError):
                comp_dom.comp_add(cfg, "blank_demo", "WebApi服务", blank=True)

    def test_cam_para_check_fake_sdk_reports_and_prunes_only_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")

            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=_FakeSdk()):
                preview = cam_dom.cam_para_check(
                    cfg,
                    serial="SN001",
                    para_file=str(para),
                    comp="通用相机组件-1",
                )

            self.assertFalse(preview.data["applied"])
            self.assertEqual(preview.data["counts"]["supported"], 2)
            self.assertEqual(preview.data["counts"]["unsupported"], 1)
            self.assertEqual(preview.data["unsupported"], ["相机去抖"])
            self.assertEqual(preview.data["camera"]["serial"], "SN001")
            statuses = {row["attribute"]: row["status"] for row in preview.data["attributes"]}
            self.assertEqual(statuses["曝光时间"], "supported")
            self.assertEqual(statuses["相机去抖"], "unsupported")
            self.assertEqual(statuses["触发模式"], "supported")
            # Preview never mutates the para file.
            self.assertEqual(para.read_text(encoding="utf-8"), _PARA_XML)

            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=_FakeSdk()):
                pruned = cam_dom.cam_para_check(
                    cfg,
                    mac="AA:BB:CC:DD:EE:01",
                    para_file=str(para),
                    prune=True,
                    apply=True,
                )

            self.assertTrue(pruned.data["applied"])
            self.assertEqual(pruned.data["prune"]["removed"], ["相机去抖"])
            self.assertEqual(pruned.data["prune"]["lines_removed"], 1)
            backup_dir = Path(pruned.data["prune"]["backup_dir"])
            self.assertTrue(backup_dir.is_dir())
            self.assertTrue((backup_dir / para.name).is_file())

            raw = para.read_bytes()
            self.assertFalse(raw.startswith(codecs.BOM_UTF8))
            rewritten = raw.decode("utf-8")
            self.assertNotIn("LineDebouncerTimeAbs", rewritten)
            self.assertIn("ExposureTime", rewritten)
            self.assertIn("TriggerMode", rewritten)
            self.assertIn("相机参数映射", rewritten)  # comments/lines preserved
            # Post-prune XML still parses with the same remaining attributes.
            remaining = cam_dom._parse_para_attributes(rewritten)
            self.assertEqual([r["attribute"] for r in remaining], ["曝光时间", "触发模式"])

    def test_cam_para_check_preserves_existing_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "BomPara.xml"
            para.write_bytes(codecs.BOM_UTF8 + _PARA_XML.encode("utf-8"))
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=_FakeSdk()):
                res = cam_dom.cam_para_check(
                    cfg, index=0, para_file=str(para), prune=True, apply=True
                )
            self.assertTrue(res.data["applied"])
            self.assertTrue(res.data["encoding"]["bom"])
            raw = para.read_bytes()
            self.assertTrue(raw.startswith(codecs.BOM_UTF8))
            self.assertNotIn(b"LineDebouncerTimeAbs", raw)

    def test_cam_configure_preview_includes_compatibility_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                res = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=False,
                )
            self.assertFalse(res.data["applied"])
            compat = res.data["para_compatibility"]
            self.assertEqual(compat["counts"]["unsupported"], 1)
            self.assertEqual(compat["unsupported"], ["相机去抖"])
            self.assertFalse(compat["cached"])
            self.assertIsNotNone(compat["cache_key"])
            self.assertIsNotNone(compat["checked_at"])
            self.assertEqual(res.data["para_pruned"], [])
            self.assertEqual(res.data["para_skipped"], ["相机去抖"])
            self.assertEqual(para.read_text(encoding="utf-8"), _PARA_XML)
            self.assertEqual(fake.force_calls, [])
            self.assertEqual(fake.dll.open_calls, 1)

    def test_cam_configure_apply_prunes_unsupported_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                res = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=True,
                )
            self.assertTrue(res.data["applied"])
            self.assertTrue(res.data["ip_applied"])
            self.assertEqual(res.data["para_pruned"], ["相机去抖"])
            self.assertEqual(res.data["para_skipped"], [])
            self.assertEqual(fake.force_calls, [("192.168.1.31", True)])
            backup_dir = Path(res.data["para_compatibility"]["backup_dir"])
            self.assertTrue(backup_dir.is_dir())
            self.assertTrue((backup_dir / para.name).is_file())
            rewritten = para.read_text(encoding="utf-8")
            self.assertNotIn("LineDebouncerTimeAbs", rewritten)
            self.assertIn("ExposureTime", rewritten)
            self.assertIn("TriggerMode", rewritten)

    def test_cam_configure_keep_unsupported_para_preserves_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                res = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), keep_unsupported_para=True, apply=True,
                )
            self.assertTrue(res.data["applied"])
            self.assertEqual(res.data["para_pruned"], [])
            self.assertEqual(res.data["para_skipped"], ["相机去抖"])
            self.assertTrue(res.data["para_compatibility"]["warnings"])
            self.assertEqual(para.read_text(encoding="utf-8"), _PARA_XML)
            self.assertEqual(len(fake.force_calls), 1)

    def test_cam_configure_busy_probe_warns_but_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk(open_ret=0x80000005)
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                res = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=True,
                )
            self.assertTrue(res.data["applied"])
            self.assertTrue(res.data["ip_applied"])
            compat = res.data["para_compatibility"]
            self.assertEqual(compat["status"], "error")
            self.assertIn("打开 GigE 相机失败", compat["error"])
            self.assertTrue(compat["warnings"])
            self.assertEqual(len(fake.force_calls), 1)
            self.assertEqual(para.read_text(encoding="utf-8"), _PARA_XML)
            cache_files = list((cfg.state_dir / "field_checks").glob("*.json"))
            self.assertEqual(len(cache_files), 1)
            cached = json.loads(cache_files[0].read_text(encoding="utf-8"))
            self.assertEqual(cached["status"], "error")

            # A failure is cached as error (short TTL) and never as success.
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                second = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=False,
                )
            self.assertTrue(second.data["para_compatibility"]["cached"])
            self.assertEqual(second.data["para_compatibility"]["status"], "error")
            self.assertIn("失败缓存", " ".join(second.data["para_compatibility"]["warnings"]))
            self.assertEqual(fake.dll.open_calls, 1)  # cache hit, no second open

    def test_cam_configure_para_strict_blocks_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                with self.assertRaises(ValidationError):
                    cam_dom.cam_configure(
                        cfg, serial="SN001", ip="192.168.1.31",
                        para_file=str(para), para_strict=True, apply=True,
                    )
            self.assertEqual(fake.force_calls, [])
            self.assertEqual(fake.row["ip"], "192.168.1.21")
            self.assertEqual(para.read_text(encoding="utf-8"), _PARA_XML)

    def test_cam_configure_probe_cache_hit_ttl_and_no_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            para = Path(tmp) / "DahuaPara.xml"
            para.write_text(_PARA_XML, encoding="utf-8")
            fake = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                first = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=False,
                )
                self.assertFalse(first.data["para_compatibility"]["cached"])
                self.assertEqual(fake.dll.open_calls, 1)

                hit = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=False,
                )
                self.assertTrue(hit.data["para_compatibility"]["cached"])
                self.assertEqual(fake.dll.open_calls, 1)  # cache hit did not open

                no_cache = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), use_cache=False, apply=False,
                )
                self.assertFalse(no_cache.data["para_compatibility"]["cached"])
                self.assertEqual(fake.dll.open_calls, 2)

            cache_file = next((cfg.state_dir / "field_checks").glob("*.json"))
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            payload["checked_at_epoch"] = time.time() - 700
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake):
                expired = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.31",
                    para_file=str(para), apply=False,
                )
            self.assertFalse(expired.data["para_compatibility"]["cached"])
            self.assertEqual(fake.dll.open_calls, 3)

    def test_project_new_static_para_preflight_warns_on_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            (cfg.bin_dir / "HikPara.xml").write_text(
                "<AttributeMap>\n"
                '  <触发模式 type="enum" NodeName="TriggerMode"/>\n'
                '  <图像宽度 type="int" NodeName="Width"/>\n'
                "</AttributeMap>\n",
                encoding="utf-8",
            )
            res = proj_dom.project_new(cfg, "para_warn", with_camera="hik", apply=False)
            self.assertFalse((cfg.project_dir / "para_warn.xml").exists())
            preflight = res.data["para_preflight"]
            self.assertFalse(preflight["ok"])
            self.assertEqual(preflight["missing_keys"], ["图像高度", "图像格式", "触发源"])
            self.assertTrue(preflight["warnings"])
            self.assertTrue(res.data["warnings"])

    def test_project_validate_camera_para_warnings_and_strict_multi_camera(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            (cfg.bin_dir / "HikPara.xml").write_text(
                "<AttributeMap>\n"
                '  <触发模式 type="enum" NodeName="TriggerMode"/>\n'
                '  <图像宽度 type="int" NodeName="Width"/>\n'
                "</AttributeMap>\n",
                encoding="utf-8",
            )
            with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
                proj_dom.project_new(cfg, "para_proj", with_camera="hik", apply=True)
                comp_dom.comp_add(cfg, "para_proj", ct.CAMERA_TYPE, blank=True, apply=True)
                comp_dom.comp_set(
                    cfg, "para_proj",
                    ["通用相机组件-2.参数描述文件=DahuaPara.xml"], apply=True,
                )

            default = proj_dom.project_validate(cfg, "para_proj")
            camera_para = default.data["camera_para"]
            self.assertFalse(camera_para["ok"])
            self.assertEqual(len(camera_para["components"]), 2)
            self.assertEqual(len(camera_para["files"]), 2)
            self.assertEqual(
                {entry["component"] for entry in camera_para["components"]},
                {"通用相机组件-1", "通用相机组件-2"},
            )
            self.assertEqual(default.returncode, 0)
            self.assertTrue(default.data["ok"])  # default is non-blocking
            joined = "\n".join(camera_para["warnings"])
            self.assertIn("HikPara.xml", joined)
            self.assertIn("DahuaPara.xml", joined)

            strict = proj_dom.project_validate(cfg, "para_proj", strict_para=True)
            self.assertFalse(strict.data["ok"])
            self.assertEqual(strict.returncode, 4)
            self.assertTrue(strict.data["strict_para"])
            self.assertTrue(any("相机参数文件" in err for err in strict.data["errors"]))


if __name__ == "__main__":
    unittest.main()
