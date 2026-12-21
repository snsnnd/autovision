"""Unit and headless sandbox integration tests for native MVP_BaseLib.dll bridge (TCP 18066 & algo bench)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

from vision_cli import host_client as hc
from vision_cli import native_client as nc
from vision_cli.config import HARNESS_ROOT, RuntimeConfig
from vision_cli.errors import RuntimeFailure, ValidationError
from vision_cli.domains import algo as algo_dom
from vision_cli.domains import buffer as buf_dom
from vision_cli.domains import doctor as doc_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import runtime as rt_dom


REAL_BIN_DIR = Path(r"D:\vision_work\bin_win64")


def _real_native_ready() -> bool:
    bridge = nc.find_native_bridge(None)
    if bridge is None or not bridge.is_file():
        return False
    if not (REAL_BIN_DIR / "MVP_BaseLib.dll").is_file():
        return False
    if not (REAL_BIN_DIR / "Com_dll" / "PowerCV.dll").is_file():
        return False
    # Skip real headless local 18066 tests only if another MVPlatform/QApp already binds 18066.
    return not nc.native_tcp_alive("127.0.0.1", nc.NATIVE_TCP_PORT, timeout=0.15)


def _make_two_blob_bmp(path: Path) -> Path:
    img = Image.new("L", (256, 256), color=20)
    draw = ImageDraw.Draw(img)
    draw.rectangle([45, 45, 85, 85], fill=240)
    draw.rectangle([150, 150, 190, 190], fill=240)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="BMP")
    return path


class NativeTransportUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.proj_dir = self.bin_dir / "Project"
        self.com_dir = self.bin_dir / "Com_dll"
        self.state_dir = self.root / "state"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.com_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.exe_path = self.bin_dir / "MVPlatform.exe"
        self.exe_path.write_bytes(b"MZ")
        self.cfg = RuntimeConfig.load(bin_dir=self.bin_dir, project_dir=self.proj_dir, state_dir=self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_incompatible_bridge_is_rejected_before_spawning(self) -> None:
        bridge = self.root / "mvp_bridge.exe"
        bridge.write_bytes(b"MZ")
        fake = {"compatible": False, "reason": "missing_exports",
                "missing_imports": ["?MVP_Initial@@YA_N_NPEAD0@Z"]}
        with (
            mock.patch.object(nc, "find_native_bridge", return_value=bridge),
            mock.patch.object(nc, "native_bridge_compatibility", return_value=fake),
            mock.patch.object(subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeFailure) as ctx:
                nc.run_bridge(self.cfg, ["tree"])
        self.assertEqual(ctx.exception.details["reason"], "bridge_incompatible")
        run.assert_not_called()

    def test_real_bridge_import_check_recognizes_known_kernel_versions(self) -> None:
        bridge = nc.find_native_bridge(None)
        old_bin = Path(r"D:\vision_work\bin_win64-MASK-TEST")
        new_bin = Path(r"D:\vision_work\bin_win64")
        if bridge is None or not bridge.is_file() or not (old_bin / "MVP_BaseLib.dll").is_file():
            self.skipTest("Requires built bridge and local 2.4/2.5 runtime DLLs")
        old_cfg = RuntimeConfig.load(bin_dir=old_bin, project_dir=old_bin / "Project", state_dir=self.state_dir)
        compat = nc.native_bridge_compatibility(old_cfg, bridge)
        self.assertFalse(compat["compatible"])
        self.assertIn("?MVP_Initial@@YA_N_NPEAD0@Z", compat["missing_imports"])
        if (new_bin / "MVP_BaseLib.dll").is_file():
            new_cfg = RuntimeConfig.load(bin_dir=new_bin, project_dir=new_bin / "Project", state_dir=self.state_dir)
            self.assertTrue(nc.native_bridge_compatibility(new_cfg, bridge)["compatible"])

    def test_parse_native_url_helpers(self) -> None:
        self.assertTrue(nc.is_native_url("native://127.0.0.1:18066"))
        self.assertFalse(nc.is_native_url("http://127.0.0.1:8080"))
        self.assertEqual(nc.parse_native_host("native://127.0.0.1:18066"), "127.0.0.1")
        self.assertEqual(nc.parse_native_host("native://10.0.0.9:18066/"), "10.0.0.9")
        self.assertEqual(nc.parse_native_host(None), "127.0.0.1")

    def test_health_distinguishes_wrong_dll_empty_tree_and_timeout_stage(self) -> None:
        payload = {"tree_ok": True, "tree": {"components": []}, "runtime_version": "2.5.2701.0",
                   "runtime_dll_path": str(self.root / "other" / "MVP_BaseLib.dll")}
        with (
            mock.patch.object(nc, "find_native_bridge", return_value=self.root / "bridge.exe"),
            mock.patch.object(nc, "native_tcp_alive", return_value=True),
            mock.patch.object(subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "data": payload}).encode())
            result = nc.native_health(self.cfg, probe=True)
            self.assertTrue(result["native_online"])
            self.assertEqual(result["components_count"], 0)
            self.assertFalse(result["runtime_dll_matches"])
            run.side_effect = subprocess.TimeoutExpired([], 1, stderr=b"VCLI_STAGE:initial\r\nVCLI_STAGE:project\r\n")
            error = nc.native_health(self.cfg, probe=True)["error"]
            self.assertEqual(error["bridge_stage"], "project")

    def test_catalog_only_for_metadata_requests_on_supported_bridge(self) -> None:
        health = {"bridge_version": "vcli-mvp-bridge-2.0.0", "capabilities": {"catalog": True}}
        base = hc.RuntimeBase("native://127.0.0.1:18066", cfg=self.cfg, native_health=health)
        with mock.patch.object(nc, "run_bridge", return_value={"attributes": [{"name": "阈值", "type_id": 1}]}) as run:
            self.assertEqual(hc.get_component_info(base, "a", metadata_only=True)["by_name"]["阈值"]["type"], 1)
            hc.get_component_info(base, "a")
            health.clear()
            hc.get_component_info(base, "a", metadata_only=True)
            self.assertEqual([c.args[1][0] for c in run.call_args_list], ["catalog", "attrs", "attrs"])

    def test_discover_base_prefers_native_18066_without_webapi_port(self) -> None:
        health = {"native_online": True, "kernel_ready": True, "tcp_open": True}
        with (
            mock.patch.dict(os.environ, {"VCLI_NO_NATIVE": ""}, clear=False),
            mock.patch.object(nc, "find_native_bridge", return_value=Path("mvp_bridge.exe")),
            mock.patch.object(nc, "native_tcp_alive", return_value=True),
            mock.patch.object(nc, "native_health", return_value=health),
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[]),
        ):
            base = hc.discover_base(self.exe_path, timeout=0.5)
        self.assertEqual(base, "native://127.0.0.1:18066")
        self.assertIsNotNone(getattr(base, "cfg", None))
        self.assertFalse(getattr(base, "evidence", {}).get("fallback", False))

    def test_discover_base_structure_failure_falls_back_to_http_with_evidence(self) -> None:
        health = {"native_online": False, "kernel_ready": False, "tcp_open": True,
                  "error": {"code": "MVP_TREE_FAILED"}}
        with (
            mock.patch.dict(os.environ, {"VCLI_NO_NATIVE": ""}, clear=False),
            mock.patch.object(nc, "native_health", return_value=health),
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[8080]),
            mock.patch.object(hc, "post_json", return_value=(200, {"compNames": ["组件管理器"]})),
        ):
            base = hc.discover_base(self.exe_path, cfg=self.cfg, timeout=0.5)
        self.assertEqual(base, "http://127.0.0.1:8080/mvp/")
        self.assertTrue(getattr(base, "evidence", {}).get("fallback"))
        self.assertEqual(getattr(base, "evidence", {}).get("actual_transport"), "http")
        self.assertEqual(getattr(base, "evidence", {}).get("fallback_reason"), "native_probe_failed")

    def test_edge_base_does_not_probe_incompatible_bridge(self) -> None:
        with (
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[18066]),
            mock.patch.object(nc, "native_bridge_compatibility", return_value={"compatible": False}),
            mock.patch.object(nc, "native_health") as probe,
        ):
            with self.assertRaisesRegex(RuntimeFailure, "WebApi"):
                hc.edge_base(self.exe_path, self.cfg)
        probe.assert_not_called()

    def test_discover_base_respects_vcli_no_native_and_http_fallback(self) -> None:
        with (
            mock.patch.dict(os.environ, {"VCLI_NO_NATIVE": "1"}, clear=False),
            mock.patch.object(nc, "find_native_bridge", return_value=Path("mvp_bridge.exe")),
            mock.patch.object(nc, "native_tcp_alive", return_value=True),
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[8080]),
            mock.patch.object(hc, "post_json", return_value=(200, {"compNames": ["组件管理器"]})),
        ):
            base = hc.discover_base(self.exe_path, timeout=0.5)
        self.assertEqual(base, "http://127.0.0.1:8080/mvp/")

    def test_timeout_hint_only_reuses_verified_http_for_same_process(self) -> None:
        timeout = {"native_online": False, "tcp_open": True, "error": {"code": "BRIDGE_TIMEOUT"}}
        with (
            mock.patch.dict(os.environ, {"VCLI_NO_NATIVE": ""}),
            mock.patch.object(hc, "_native_timeout", None),
            mock.patch.object(hc, "_native_listener_pid", return_value=10) as owner,
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[18066, 8090]),
            mock.patch.object(nc, "native_health", return_value=timeout) as probe,
            mock.patch.object(hc, "post_json", return_value=(200, {"compNames": ["cam"]})) as http,
        ):
            hc.discover_base(self.exe_path, cfg=self.cfg)
            again = hc.discover_base(self.exe_path, cfg=self.cfg)
            self.assertTrue(again.evidence["native_health"]["cached_timeout"])
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(http.call_count, 2)
            with self.assertRaisesRegex(RuntimeFailure, "探针超时"):
                hc.discover_base(self.exe_path, cfg=self.cfg, route=hc.RuntimeRoute(transport="native"))
            self.assertEqual(probe.call_count, 2)
            owner.return_value = 11
            probe.return_value = {"native_online": True}
            self.assertTrue(nc.is_native_url(hc.discover_base(self.exe_path, cfg=self.cfg)))
            self.assertEqual(http.call_count, 2)

    def test_host_client_native_dispatch_and_strict_verify(self) -> None:
        import io

        base = "native://127.0.0.1:18066"
        comp_info = {
            "component": "斑点分析工具-1",
            "attributes": [
                {"name": "阈值", "value": "100", "type": 1, "type_name": "int", "range": ""},
                {"name": "结果", "value": "通过", "type": 5, "type_name": "string", "range": ""},
            ],
        }
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), color=(12, 34, 56)).save(buf, format="PNG")
        sample_png = buf.getvalue()
        with (
            mock.patch.object(nc, "get_components", return_value=["组件管理器", "斑点分析工具-1"]) as m_tree,
            mock.patch.object(nc, "get_component_info", return_value=comp_info) as m_info,
            mock.patch.object(
                nc,
                "get_attr_values",
                side_effect=[
                    {"values": {"斑点分析工具-1.阈值": "120"}, "missing": ["斑点分析工具-1.不存在"]},
                    {"values": {"斑点分析工具-1.阈值": "120"}, "missing": []},
                ],
            ) as m_get,
            mock.patch.object(nc, "set_attributes", return_value={"updated": {"斑点分析工具-1.阈值": "120"}, "failed": []}) as m_set,
            mock.patch.object(nc, "snap_component_image", return_value=(sample_png, {"component": "斑点分析工具-1", "width": 8, "height": 8})) as m_snap,
        ):
            self.assertEqual(hc.get_components(base), ["组件管理器", "斑点分析工具-1"])
            self.assertEqual(hc.get_component_info(base, "斑点分析工具-1")["component"], "斑点分析工具-1")
            partial = hc.get_attributes_partial(base, ["斑点分析工具-1.阈值", "斑点分析工具-1.不存在"])
            self.assertEqual(partial["values"], {"斑点分析工具-1.阈值": "120"})
            self.assertEqual(partial["missing"], ["斑点分析工具-1.不存在"])

            res = hc.set_attributes_verified(base, [("斑点分析工具-1.阈值", "120")], strict=True)
            self.assertEqual(res["server"]["text"], "OK")
            self.assertTrue(res["writes"][0]["consistent"])

            img = hc.get_image(base, "斑点分析工具-1.输出图像", out_fmt="png")
            self.assertIsNotNone(img)
            self.assertTrue(img.raw_bytes.startswith(b"\x89PNG"))
            self.assertEqual((img.width, img.height), (8, 8))

        m_tree.assert_called_once()
        self.assertGreaterEqual(m_info.call_count, 2)
        # First get is the partial probe; second is the post-set independent readback.
        self.assertEqual(m_get.call_count, 2)
        self.assertEqual(res["readback_source"], "independent_get")
        m_set.assert_called_once()
        m_snap.assert_called_once()

    def test_partial_get_only_splits_explicit_404(self) -> None:
        base = "http://127.0.0.1:8090/mvp/"

        def fake_post(url, payload, **_kwargs):
            names = payload.get("attrNames") or []
            if "组件.缺失" in names:
                raise hc.RuntimeFailure("HTTP 404", details={"http_status": 404})
            return 200, {"attrNames": names, "attrVals": [f"v-{n}" for n in names]}

        with mock.patch.object(hc, "post_json", side_effect=fake_post):
            res = hc.get_attributes_partial(base, ["组件.存在", "组件.缺失"])
        self.assertEqual(res["values"]["组件.存在"], "v-组件.存在")
        self.assertEqual(res["missing"], ["组件.缺失"])
        self.assertGreaterEqual(res["probe_count"], 2)

        # 500 / timeout-like failures must propagate, not become "missing".
        with mock.patch.object(
            hc, "post_json",
            side_effect=hc.RuntimeFailure("HTTP 500", details={"http_status": 500}),
        ):
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_attributes_partial(base, ["组件.存在", "组件.缺失"])
        with mock.patch.object(
            hc, "post_json",
            side_effect=hc.RuntimeFailure("无法连接 WebApi", details={}),
        ):
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_attributes_partial(base, ["组件.存在"])

    def test_unnamed_short_array_and_named_reorder_are_rejected(self) -> None:
        base = "http://127.0.0.1:8090/mvp/"
        with mock.patch.object(hc, "post_json", return_value=(200, {"attrVals": ["1"]})):
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_attributes(base, ["a", "b"])
        with mock.patch.object(
            hc, "post_json",
            return_value=(200, {"attrNames": ["b", "a"], "attrVals": ["1", "2"]}),
        ):
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_attributes(base, ["a", "b"])
        with mock.patch.object(
            hc, "post_json",
            return_value=(200, {"attrNames": ["a", "a"], "attrVals": ["1", "2"]}),
        ):
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_attributes(base, ["a", "b"])

    def test_attr_info_outputs_only_uses_native_output_metadata(self) -> None:
        rows = [
            {"name": "检测结果", "value": "通过", "type": 5, "range": "", "output": True},
            {"name": "阈值", "value": "100", "type": 1, "range": "", "output": False},
        ]
        with (
            mock.patch.object(nc, "native_health", return_value={
                "native_online": True, "kernel_ready": True, "tcp_open": True,
            }),
            mock.patch.object(nc, "get_component_info", return_value={"component": "工具-1", "attributes": rows}),
        ):
            with tempfile.TemporaryDirectory() as td:
                cfg = RuntimeConfig.load(state_dir=td)
                res = rt_dom.attr_info(
                    cfg, "工具-1", outputs_only=True, url="native://127.0.0.1:18066"
                )
        self.assertEqual([row["name"] for row in res.data["attributes"]], ["检测结果"])

    def test_remote_image_report_parsing_and_validation(self) -> None:
        import ctypes

        struct = nc._image_report_struct()
        self.assertEqual(ctypes.sizeof(struct), 48)
        header = struct()
        header.left = 0
        header.top = 0
        header.right = 8
        header.bottom = 4
        header.ImageType = 2  # RGB24
        header.ImageSize = 8 * 4 * 3
        header.m_bOK = True
        raw = bytes(header) + b"\x01" * 96
        parsed = nc.parse_image_report(raw)
        self.assertEqual((parsed["width"], parsed["height"], parsed["bpp"]), (8, 4, 3))
        self.assertEqual(len(parsed["pixels"]), 96)
        self.assertEqual(parsed["header_size"], 48)

        with self.assertRaises(RuntimeFailure):
            nc.parse_image_report(bytes(header) + b"\x00" * 10)  # truncated pixels
        header.ImageType = 99
        with self.assertRaises(RuntimeFailure):
            nc.parse_image_report(bytes(header) + b"\x00" * 96)

    def test_native_image_carries_shape_summary_without_claiming_atomic(self) -> None:
        import io

        buf = io.BytesIO()
        Image.new("RGB", (8, 8), color=(1, 2, 3)).save(buf, format="PNG")
        shapes = {
            "standard": {"type": "rect", "raw_type": 0, "bbox": [0, 0, 8, 8]},
            "actual": {"type": "unsupported", "raw_type": 12, "note": "unsupported_shape_type"},
            "region": {"type": "circle", "raw_type": 1, "center": [4, 4], "radius": 3},
        }
        meta = {
            "component": "斑点分析工具-1",
            "width": 8,
            "height": 8,
            "shapes": shapes,
            "atomic": False,
            "sync_status": "component_result",
        }
        with mock.patch.object(nc, "snap_component_image", return_value=(buf.getvalue(), meta)):
            img = hc.get_image("native://127.0.0.1:18066", "斑点分析工具-1.输出图像", out_fmt="png")
        self.assertIsNotNone(img)
        self.assertEqual(img.shapes, shapes)
        self.assertFalse(img.atomic)
        self.assertEqual(img.sync_status, "component_result")
        self.assertEqual(img.source, "native_component_result")

    def test_native_command_is_explicitly_unsupported(self) -> None:
        with self.assertRaises(hc.RuntimeFailure) as ctx:
            hc.execute_cmd_json("native://127.0.0.1:18066", '{"cmd":"x"}')
        self.assertEqual(ctx.exception.details["code"], "NATIVE_COMMAND_UNSUPPORTED")

    def test_native_set_requires_independent_readback(self) -> None:
        base = "native://127.0.0.1:18066"
        with (
            mock.patch.object(
                nc, "set_attributes",
                return_value={"updated": {"组件.阈值": "120"}, "failed": []},
            ),
            mock.patch.object(
                nc, "get_attr_values",
                side_effect=hc.RuntimeFailure("readback failed", details={"code": "BRIDGE_TIMEOUT"}),
            ),
        ):
            with self.assertRaises(ValidationError) as ctx:
                hc.set_attributes_verified(base, [("组件.阈值", "120")])
        self.assertTrue(ctx.exception.partial)
        self.assertIn("独立读回失败", str(ctx.exception))

        with (
            mock.patch.object(
                nc, "set_attributes",
                return_value={"updated": {"组件.阈值": "120"}, "failed": []},
            ),
            mock.patch.object(
                nc, "get_attr_values",
                return_value={"values": {"组件.阈值": "99"}, "missing": []},
            ),
        ):
            with self.assertRaises(ValidationError) as ctx2:
                hc.set_attributes_verified(base, [("组件.阈值", "120")])
        self.assertTrue(ctx2.exception.partial)
        self.assertEqual(ctx2.exception.details["writes"][0]["readback"], "99")

    def test_doctor_and_host_state_report_native_bridge(self) -> None:
        with (
            mock.patch.object(nc, "find_native_bridge", return_value=Path("dist/mvp_bridge/mvp_bridge.exe")),
            mock.patch.object(nc, "native_tcp_alive", return_value=True),
        ):
            doc = doc_dom.doctor(self.cfg)
        self.assertTrue(doc.data["ok"])
        self.assertTrue(doc.data["native_bridge_ready"])
        self.assertTrue(doc.data["native_18066_online"])
        self.assertFalse(doc.data["webapi_ready"])
        checks_by_name = {row["name"]: row for row in doc.data["checks"]}
        self.assertTrue(checks_by_name["native_bridge"]["ok"])
        self.assertFalse(checks_by_name["webapi_dll"]["required"])

        fake_proc = mock.MagicMock(pid=4242)
        with (
            mock.patch("vision_cli.win_ui.target_paths", return_value=(self.exe_path, self.bin_dir)),
            mock.patch("vision_cli.win_ui.running_processes", return_value=[fake_proc]),
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[18066]),
            mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
            mock.patch.object(
                hc,
                "get_attributes",
                return_value={"组件管理器.当前工程名称": "demo", "组件管理器.工作状态": "正在运行"},
            ),
            mock.patch.object(hc, "get_components", return_value=["组件管理器", "图像检测器-1"]),
        ):
            st = host_dom.host_state(self.cfg)
        self.assertEqual(st.data["transport"], "native_18066")
        self.assertEqual(st.data["runtime_transport"], "native_18066")
        self.assertTrue(st.data["native_online"])
        self.assertFalse(st.data["webapi_online"])
        self.assertEqual(st.data["components_count"], 2)


class RealNativeHeadlessSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.proj_dir = self.root / "projects"
        self.proj_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = RuntimeConfig.load(bin_dir=REAL_BIN_DIR, project_dir=self.proj_dir, state_dir=self.state_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_auto_tune_grid_uses_warm_session(self) -> None:
        bmp = _make_two_blob_bmp(self.root / "samples" / "two_blobs.bmp")
        res = algo_dom.algo_auto_tune(
            self.cfg,
            "斑点分析工具",
            image=str(bmp),
            space={"二值化下限值": ["80", "140"], "二值化上限值": ["255"]},
            objective={"metric": "当前斑点个数", "goal": "target", "target": 2, "tolerance": 0},
            constraints=[{"metric": "检测结果", "eq": "通过"}],
            strategy="grid",
            max_evals=2,
            wait_ms=3000,
        )
        self.assertEqual(res.data["execution_mode"], "native_session")
        self.assertEqual(res.data["candidates_evaluated"], 2)
        self.assertIsNotNone(res.data["best"])
        self.assertTrue(all(row["status"] == "ok" for row in res.data["results"]))
        self.assertTrue(all(row["image"] is None for row in res.data["results"]))

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_contour_region_rejects_rgb_input(self) -> None:
        rgb = self.root / "samples" / "rgb.bmp"
        rgb.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), color=(10, 20, 30)).save(rgb, format="BMP")
        with self.assertRaises(RuntimeFailure) as ctx:
            nc.contour_region(
                self.cfg, "图像预处理工具", image=rgb, out=self.root / "contour.bmp",
                local=True, timeout=30.0,
            )
        self.assertIn("MONO8", str(ctx.exception))

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_contour_region_mono8_succeeds(self) -> None:
        mono = self.root / "samples" / "mono_rect.bmp"
        mono.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("L", (64, 64), color=20)
        ImageDraw.Draw(img).rectangle([16, 16, 48, 48], fill=240)
        img.save(mono, format="BMP")
        out_bmp = self.root / "contour_mono.bmp"
        res = nc.contour_region(
            self.cfg, "图像预处理工具", image=mono, out=out_bmp, params="1,10,30",
            local=True, timeout=30.0,
        )
        self.assertEqual(res.get("command_id"), 401)
        self.assertEqual(res.get("component"), "图像预处理工具")
        self.assertEqual(res.get("width"), 64)
        self.assertEqual(res.get("height"), 64)
        self.assertTrue(out_bmp.is_file())
        self.assertGreater(out_bmp.stat().st_size, 100)

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_script_read_write_delete_roundtrip(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        written = nc.script_write(
            self.cfg, scripts, "demo.c",
            content="// 中文注释\nint main(){return 0;}\n", local=True, timeout=40.0,
        )
        self.assertTrue(written["verified"])
        self.assertEqual(written["new"]["size"], written["new"]["size"])
        read_back = nc.script_read(self.cfg, scripts, "demo.c", local=True, timeout=40.0)
        self.assertIn("中文注释", read_back["text"])
        self.assertEqual(read_back["hash"], written["new"]["hash"])
        self.assertTrue((scripts / "demo.c").is_file())
        deleted = nc.script_delete(self.cfg, scripts, "demo.c", local=True, timeout=40.0)
        self.assertTrue(deleted["deleted"])
        self.assertFalse((scripts / "demo.c").exists())

    def test_script_commands_reject_path_traversal(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(RuntimeFailure) as ctx:
            nc.script_read(self.cfg, scripts, "..\\outside.c", local=True, timeout=30.0)
        self.assertTrue(
            "越界" in str(ctx.exception) or "单层文件名" in str(ctx.exception),
            str(ctx.exception),
        )

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_event_listener_shuts_down_cleanly(self) -> None:
        result = nc.listen_events(self.cfg, duration_ms=250, max_events=32, local=True)
        self.assertEqual(result["sync_status"], "event_received")
        self.assertGreaterEqual(result["dropped"], 0)
        for event in result["events"]:
            self.assertEqual(event["sync_status"], "event_received")
            self.assertIn("major", event)
        # The bridge exits cleanly (MVP_Clear) after the bounded listen window.
        probe = nc.run_bridge(self.cfg, ["probe", "--libs", "BasePackage;PowerCV;"], local=True, timeout=25.0)
        self.assertTrue(probe.get("local"))

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_schema_probe_reads_and_deletes_factory(self) -> None:
        probe = nc.probe_schema(self.cfg, "斑点分析工具")
        self.assertEqual(probe["schema_source"], "native_runtime")
        self.assertTrue(probe["verified"])
        names = {row["name"] for row in probe["attributes"]}
        self.assertIn("检测结果", names)
        self.assertIn("当前斑点个数", names)
        # The temporary component must be deleted, not leaked into the tree.
        tree = nc.run_bridge(self.cfg, ["tree", "--libs", "BasePackage;PowerCV;"], local=True, timeout=25.0)
        self.assertNotIn(probe["instance"], tree.get("components") or [])

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_project_save_verifies_file(self) -> None:
        # The kernel's save dialog takes a file name; it lands in the isolated
        # sandbox Project directory, never in bin_win64.
        res = nc.save_project(self.cfg, "sandbox_save.xml", local=True, timeout=40.0)
        self.assertTrue(res["verified"])
        saved = Path(res["path"])
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.parent.name, "Project")
        self.assertIn(str(self.cfg.state_dir), str(saved))
        text = saved.read_text(encoding="utf-8", errors="replace")
        self.assertGreater(len(text), 0)
        self.assertIn("<", text)

    @unittest.skipUnless(_real_native_ready(), "Requires mvp_bridge.exe, MVP_BaseLib.dll, PowerCV.dll and free port 18066")
    def test_real_native_probe_algo_bench_and_baseline_native(self) -> None:
        # 1. Local probe & tree directly against real MVP_BaseLib.dll inside isolated state sandbox
        probe = nc.run_bridge(self.cfg, ["probe", "--libs", "BasePackage;PowerCV;"], local=True, timeout=25.0)
        self.assertTrue(probe.get("local"))
        self.assertTrue(probe.get("license_ok"))
        self.assertTrue(probe.get("port_18066_open"))
        tree = nc.run_bridge(self.cfg, ["tree", "--libs", "BasePackage;PowerCV;"], local=True, timeout=25.0)
        self.assertIn("斑点分析工具", tree.get("factories") or [])
        self.assertIn("图像检测器", tree.get("factories") or [])

        # 2. algo info --with-doc
        info = algo_dom.algo_info(self.cfg, "斑点分析工具", with_doc=True, compact=True)
        self.assertEqual(info.returncode, 0)
        self.assertEqual(info.data.get("name"), "斑点分析工具")

        # 3. algo bench + single-parameter sweep on synthetic 2-blob BMP (auto-ROI default + explicit sweep)
        bmp = _make_two_blob_bmp(self.root / "samples" / "two_blobs.bmp")
        out_dir = self.root / "bench_out"
        bench = algo_dom.algo_bench(
            self.cfg,
            "斑点分析工具",
            image=str(bmp),
            sweep="二值化下限值=80,140",
            out_dir=str(out_dir),
            wait_ms=2500,
            timeout=30.0,
        )
        self.assertEqual(bench.returncode, 0, msg=json.dumps(bench.data, ensure_ascii=False))
        runs = bench.data.get("results") or []
        self.assertEqual(len(runs), 2)
        for row in runs:
            self.assertGreaterEqual(int(row.get("frames_sent") or 0), 1)
            outputs = row.get("outputs") or {}
            self.assertEqual(str(outputs.get("当前斑点个数")), "2")
            self.assertEqual(str(outputs.get("检测结果")), "通过")
            img_path = Path((row.get("image") or {}).get("path") or "")
            self.assertTrue(img_path.is_file(), msg=f"Missing rendered bench image: {img_path}")

        # 4. buffer baseline-run --mode native on ingested golden sample
        ingest = buf_dom.buffer_ingest(
            self.cfg,
            "native_blob_proj",
            image=str(bmp),
            status="ok",
            note="synthetic two-blob sample",
            pinned=True,
        )
        self.assertEqual(ingest.returncode, 0)
        cid = ingest.data["record"]["capture_id"]

        spec_payload = json.dumps(
            {
                "evaluator": {"algo": "斑点分析工具"},
                "cases": [
                    {
                        "case_id": cid,
                        "capture_id": cid,
                        "image_path": str(bmp),
                        "expect": {
                            "status": "ok",
                            "targets": {
                                "当前斑点个数": {"eq": 2},
                                "检测结果": {"eq": "通过"},
                            },
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )
        bset = buf_dom.buffer_baseline_set(self.cfg, "native_blob_proj", spec=spec_payload, apply=True)
        self.assertEqual(bset.returncode, 0)
        self.assertTrue(bset.data["applied"])

        brun = buf_dom.buffer_baseline_run(
            self.cfg,
            "native_blob_proj",
            mode="native",
            algo="斑点分析工具",
            timeout=30.0,
        )
        self.assertEqual(brun.returncode, 0, msg=json.dumps(brun.data, ensure_ascii=False))
        self.assertEqual(brun.data.get("exec_mode"), "native")
        self.assertEqual(brun.data.get("passed_count"), 1)
        self.assertEqual(brun.data.get("regressed_count"), 0)


if __name__ == "__main__":
    unittest.main()
