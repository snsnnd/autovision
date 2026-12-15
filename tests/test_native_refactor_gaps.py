"""Tests covering remaining native-kernel refactor items:
- Error envelope code/transport/source/retryable fields
- project_new default with_webapi=False and --with-webapi opt-in
- Native diagnose (transport, device_status, comm_status, topology, fault priority)
- Catalog native_catalog_cache persistence and native-refresh
- Camera native-status, trigger-save, and trigger-restore
- attr info --changed-only and snap --shape-only
- ConnectOnlyCollector draining NativeSession event queue
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import catalog, host_client as hc, native_client as nc, xml_store as xs
from vision_cli.buffer_store import CollectorConfig, ConnectOnlyCollector
from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom, cam as cam_dom, diagnose as diag_dom, project as proj_dom, runtime as rt_dom
from vision_cli.envelope import CommandResult, run_command
from vision_cli.errors import ValidationError


def _make_env(root: Path) -> RuntimeConfig:
    bin_dir = root / "bin"
    proj_dir = root / "projects"
    state_dir = root / "state"
    (bin_dir / "Com_dll").mkdir(parents=True, exist_ok=True)
    (bin_dir / "Project").mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
    (bin_dir / "Com_dll" / "BasePackage.dll").write_bytes(b"MZ")
    (bin_dir / "Com_dll" / "HKDriver.dll").write_bytes(b"MZ")
    (bin_dir / "Com_dll" / "PowerCV.dll").write_bytes(b"MZ")
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


class NativeRefactorCompletionTests(unittest.TestCase):
    def test_error_envelope_emits_code_transport_source_retryable(self) -> None:
        buf = io.StringIO()

        def fail_fn() -> CommandResult:
            raise ValidationError(
                "shape unsupported",
                code="NATIVE_SHAPE_UNSUPPORTED",
                transport="http_webapi",
                source="webapi_component_image",
                retryable=False,
            )

        with mock.patch("sys.stdout", buf):
            rc = run_command("snap", True, fail_fn)
        self.assertEqual(rc, 4)
        parsed = json.loads(buf.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["code"], "NATIVE_SHAPE_UNSUPPORTED")
        self.assertEqual(parsed["transport"], "http_webapi")
        self.assertEqual(parsed["source"], "webapi_component_image")
        self.assertIs(parsed["retryable"], False)

    def test_project_new_defaults_without_webapi_and_supports_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            res = proj_dom.project_new(cfg, "pure_native", apply=True)
            self.assertEqual(res.returncode, 0)
            txt = xs.read_text(cfg.project_dir / "pure_native.xml")
            self.assertNotIn("WebApi服务-", txt)

            tpl_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="WebApi服务" type="2"><创建的组件 type="1"><Val>WebApi服务-1;</Val></创建的组件></Component>\r\n'
                + '<Component name="WebApi服务-1" type="2"><启动服务 type="1"><Val>true</Val></启动服务><服务端口号 type="1"><Val>8090</Val></服务端口号></Component>\r\n'
            )
            (cfg.project_dir / "tpl_webapi.xml").write_text(tpl_xml, encoding="utf-8")
            res_web = proj_dom.project_new(cfg, "legacy_web", with_webapi=True, port=8095, apply=True)
            self.assertEqual(res_web.returncode, 0)
            txt_web = xs.read_text(cfg.project_dir / "legacy_web.xml")
            self.assertIn("WebApi服务-1", txt_web)
            self.assertIn("<Val>8095</Val>", txt_web)

    def test_diagnose_native_device_offline_and_comm_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            proj_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="海康相机设备" type="1"><创建的组件 type="1"><Val>海康相机设备-1;</Val></创建的组件></Component>\r\n'
                + '<Component name="海康相机设备-1" type="2"><发送帧数 type="1"><Val>0</Val></发送帧数><Component name="图像发送槽" type="2"><接收槽位列表 type="1"><Val>图像检测器-2:图像接收槽;</Val></接收槽位列表></Component></Component>\r\n'
                + '<Component name="图像检测器" type="1"><创建的组件 type="1"><Val>图像检测器-2;</Val></创建的组件></Component>\r\n'
                + '<Component name="图像检测器-2" type="2"><Component name="图像接收槽" type="2"><发送槽位 type="1"><Val>海康相机设备-1:图像发送槽</Val></发送槽位></Component></Component>\r\n'
                + '<Component name="PCP平台接口组件" type="1"><创建的组件 type="1"><Val>PCP平台接口组件-1;</Val></创建的组件></Component>\r\n'
                + '<Component name="PCP平台接口组件-1" type="2"></Component>\r\n'
                + '<Component name="槽位连接线" type="1"><创建的组件 type="1"><Val>槽位连接线-1;</Val></创建的组件></Component>\r\n'
                + '<Component name="槽位连接线-1" type="2"><发送槽位 type="1"><Val>海康相机设备-1:图像发送槽</Val></发送槽位><接收槽位 type="1"><Val>图像检测器-2:图像接收槽</Val></接收槽位><槽位类型 type="1"><Val>1</Val></槽位类型></Component>\r\n'
            )
            (cfg.project_dir / "diag_native.xml").write_text(proj_xml, encoding="utf-8")

            with (
                mock.patch("vision_cli.domains.project.project_validate", return_value=CommandResult(data={"ok": True, "issues": [], "errors": []})),
                mock.patch("vision_cli.domains.host.host_status", return_value=mock.Mock(data={"running": True})),
                mock.patch.object(nc, "native_health", return_value={"bridge_available": True, "port_18066_open": True, "license_ok": True}),
                mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
                mock.patch.object(hc, "get_components", return_value=["组件管理器", "海康相机设备-1", "图像检测器-2", "PCP平台接口组件-1"]),
                mock.patch.object(hc, "get_attributes_partial", return_value={"values": {"组件管理器.当前工程名称": "diag_native"}, "missing": [], "errors": {}}),
                mock.patch("vision_cli.domains.comm.comm_image_device_status", side_effect=[
                    CommandResult(data={"component": "海康相机设备-1", "running": False}),
                    CommandResult(data={"component": "图像检测器-2", "running": True}),
                ]),
                mock.patch("vision_cli.domains.comm.comm_platform_list", return_value=CommandResult(data={"component": "PCP平台接口组件-1", "names": ["PLC_MAIN"]})),
            ):
                dres = diag_dom.diagnose_project(cfg, "diag_native", live=True)

            self.assertEqual(dres.data["transport"], "native_18066")
            self.assertEqual(dres.data["verdict"], "device_offline")
            self.assertTrue(dres.data["license_ok"])
            self.assertTrue(dres.data["component_tree_ok"])
            self.assertEqual(dres.data["comm_status"][0]["platforms"], ["PLC_MAIN"])

    def test_catalog_native_cache_and_algo_info_surface(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            fake_probe = {
                "factory": "海康相机设备",
                "describe": "Hikvision GigE/USB Camera",
                "attributes": [{"name": "触发模式", "value": "外触发", "output": False}],
                "slots": [{"name": "图像发送槽", "type": 1}],
            }
            fake_session = mock.MagicMock()
            fake_session.__enter__.return_value = fake_session
            fake_session.__exit__.return_value = None
            fake_session.request.return_value = {"data": fake_probe}
            with mock.patch("vision_cli.native_session.NativeSession", return_value=fake_session):
                ref = catalog.refresh_native_catalog(cfg, types=["海康相机设备"], libs="BasePackage;HKDriver;")

            self.assertEqual(ref["updated_count"], 1)
            self.assertTrue(Path(ref["cache_path"]).is_file())

            with mock.patch("vision_cli.catalog.scan_catalog", return_value={
                "海康相机设备": {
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
            }):
                shown = catalog.show_type(cfg, "海康相机设备")
                self.assertIn("cached_native_schema", shown)
                self.assertEqual(shown["cached_native_schema"]["source"], "native_schema_cache")
                ainfo = algo_dom.algo_info(cfg, "海康相机设备", compact=True)
                self.assertEqual(ainfo.data["schema_source"], "native_schema_cache")
                self.assertFalse(ainfo.data["schema_verified"])

    def test_cam_native_status_and_trigger_save_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            base = "native://127.0.0.1:18066"
            cam_info = {
                "component": "海康相机设备-1",
                "describe": "Camera",
                "attributes": [
                    {"name": "触发模式", "value": "软触发", "type": "string", "range": "", "readonly": False},
                    {"name": "曝光时间", "value": "1500", "type": "int", "range": "", "readonly": False},
                    {"name": "采集帧数", "value": "42", "type": "int", "range": "", "readonly": True},
                ],
            }
            with (
                mock.patch.object(hc, "discover_base", return_value=base),
                mock.patch.object(hc, "get_components", return_value=["组件管理器", "海康相机设备-1"]),
                mock.patch.object(hc, "get_component_info", return_value=cam_info),
                mock.patch("vision_cli.domains.comm.comm_image_device_status", return_value=CommandResult(data={"running": True})),
            ):
                st = cam_dom.cam_native_status(cfg)
                self.assertEqual(st.data["transport"], "native_18066")
                self.assertTrue(st.data["cameras"][0]["device_running"])
                self.assertEqual(st.data["cameras"][0]["attributes"]["触发模式"], "软触发")

                saved = cam_dom.cam_trigger_save(cfg, "海康相机设备-1", name="snap1")
                self.assertEqual(saved.data["count"], 2)
                sid = saved.data["snapshot_id"]

                prev = cam_dom.cam_trigger_restore(cfg, sid, apply=False)
                self.assertFalse(prev.data["applied"])
                self.assertEqual(prev.data["effect_tier"], "previewed")

            with (
                mock.patch.object(hc, "discover_base", return_value=base),
                mock.patch.object(
                    hc,
                    "set_attributes_verified",
                    return_value={
                        "writes": [{"attribute": "海康相机设备-1.触发模式", "consistent": True}],
                        "transport": "native",
                        "readback_source": "independent_get",
                    },
                ) as m_set,
            ):
                applied = cam_dom.cam_trigger_restore(cfg, sid, apply=True)
                self.assertTrue(applied.data["applied"])
                self.assertEqual(applied.data["effect_tier"], "runtime_verified")
                m_set.assert_called_once()

    def test_attr_info_changed_only_and_snap_shape_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            proj_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="斑点分析工具-1" type="2"><二值化下限值 type="1"><Val>128</Val></二值化下限值><最小斑点个数 type="1"><Val>1</Val></最小斑点个数></Component>\r\n'
            )
            (cfg.project_dir / "p1.xml").write_text(proj_xml, encoding="utf-8")
            live_info = {
                "component": "斑点分析工具-1",
                "describe": "",
                "attributes": [
                    {"name": "二值化下限值", "value": "95", "type": "int", "range": "", "output": False},
                    {"name": "最小斑点个数", "value": "1", "type": "int", "range": "", "output": False},
                    {"name": "当前斑点个数", "value": "2", "type": "int", "range": "", "output": True},
                ],
                "duplicate_names": [],
            }
            with (
                mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
                mock.patch.object(hc, "get_component_info", return_value=live_info),
            ):
                ch = rt_dom.attr_info(cfg, "斑点分析工具-1", changed_only=True, project="p1", compact=True)
                names = [r["name"] for r in ch.data["attributes"]]
                self.assertEqual(names, ["二值化下限值", "当前斑点个数"])
                self.assertEqual(ch.data["baseline_source"], "project_xml")

            fake_payload = hc.ImagePayload(
                attribute="斑点分析工具-1.输出图像",
                width=256,
                height=256,
                img_type="shape",
                raw_bytes=b"",
                shapes={"actual": {"type": "rect", "bounds": [10, 10, 50, 50]}},
                source="native_component_result",
                atomic=False,
                sync_status="component_result",
            )
            with (
                mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
                mock.patch.object(hc, "get_component_info", return_value={
                    "component": "斑点分析工具-1",
                    "attributes": [{"name": "输出图像", "value": "0"}],
                    "duplicate_names": [],
                }),
                mock.patch.object(hc, "get_attributes", return_value={}),
                mock.patch.object(hc, "get_image", return_value=fake_payload),
            ):
                sn = rt_dom.snap(cfg, "斑点分析工具-1", shape_only=True, compact=True)
                self.assertTrue(sn.data["image"]["shape_only"])
                self.assertEqual(sn.data["image"]["shapes"]["actual"]["type"], "rect")
                self.assertNotIn("path", sn.data["image"])

            with (
                mock.patch.object(hc, "discover_base", return_value="http://127.0.0.1:8090/mvp/"),
                mock.patch.object(hc, "get_component_info", return_value={
                    "component": "斑点分析工具-1",
                    "attributes": [{"name": "输出图像", "value": "0"}],
                    "duplicate_names": [],
                }),
                mock.patch.object(hc, "get_attributes", return_value={}),
            ):
                with self.assertRaises(ValidationError) as ctx:
                    rt_dom.snap(cfg, "斑点分析工具-1", shape_only=True)
                self.assertEqual(ctx.exception.code, "NATIVE_SHAPE_UNSUPPORTED")

    def test_collector_drains_native_event_queue_and_triggers_sample(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            spec = CollectorConfig(
                project="ev_proj",
                snap_comp="图像检测器-1",
                sample_interval_s=999.0,
            )
            collector = ConnectOnlyCollector(cfg, spec)
            collector._last_sample_by_source["图像检测器-1"] = 1e12  # not interval-due
            fake_sess = mock.MagicMock()
            fake_sess.request.return_value = {
                "data": {"events": [{"major": 7, "minor": 1, "component": "图像检测器-1"}]}
            }
            collector._native_session = fake_sess

            with (
                mock.patch.object(collector, "_check_host", return_value={"connected": True, "base": "native://127.0.0.1:18066", "reason": "ok"}),
                mock.patch.object(collector, "_sample_source", return_value={"capture_id": "cap-ev-1"}) as m_sample,
            ):
                out = collector.run_once()

            m_sample.assert_called_once()
            self.assertEqual(out["ingested_ids"], ["cap-ev-1"])
            self.assertEqual(collector.status_snapshot()["native_events_seen"], 1)
            collector.close()
            fake_sess.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
