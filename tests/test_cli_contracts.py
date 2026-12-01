"""Isolated unit and local-stub contract tests for vision_cli."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import host_client as hc  # noqa: E402
from vision_cli import xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import runtime as rt_dom  # noqa: E402
from vision_cli.errors import ConflictError, UsageError, ValidationError  # noqa: E402


def _make_jpeg_bytes(width: int = 32, height: int = 24, gray: int = 180) -> bytes:
    img = Image.new("RGB", (width, height), (gray, gray, gray))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _StubState:
    def __init__(self) -> None:
        self.attrs = {
            "组件管理器.当前工程名称": "stub_proj",
            "组件管理器.工作状态": "正在运行",
            "颜色统计工具-5.区域位置": "(0,0),(10,10)",
            "颜色统计工具-5.实际均值": "180;",
            "检测结果综合-4.检测总数": "1",
        }
        self.info_payload = {
            "compDescribe": "stub",
            "attrNames": ["区域位置", "实际均值", "开关", "模式", "输出图像"],
            "attrVals": ["(0,0),(10,10)", "180;", "true", "A", ""],
            "attrTypes": [100, 3, 5, 4, 0],
            "attrRanges": ["", "", "", "A;B;", ""],
        }
        self.set_response = "OK"
        self.jpg = _make_jpeg_bytes()
        self.bump_on_get = False
        self.bump_schedule: list[int] = []
        self.empty_image = False
        self.log_on_empty_image: Path | None = None
        self.cmd_result = json.dumps({"status": "ok", "code": 42})


def _start_stub_server(state: _StubState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            req = json.loads(raw)
            route = self.path.rsplit("/", 1)[-1]

            if route == "get-components-list":
                body = json.dumps({"compNames": ["组件管理器", "颜色统计工具-5", "检测结果综合-4"]}).encode("utf-8")
                self._send(200, body)
            elif route == "get-component-info":
                comp_name = req.get("compName")
                if comp_name == "检测结果综合-4":
                    self._send(200, json.dumps({
                        "compDescribe": "agg",
                        "attrNames": ["检测总数"],
                        "attrVals": [state.attrs.get("检测结果综合-4.检测总数", "1")],
                        "attrTypes": [1],
                        "attrRanges": [""],
                    }).encode("utf-8"))
                else:
                    self._send(200, json.dumps(state.info_payload).encode("utf-8"))
            elif route == "get-attributes":
                names = req.get("attrNames", [])
                if "检测结果综合-4.检测总数" in names:
                    if state.bump_schedule:
                        delta = state.bump_schedule.pop(0)
                        if delta:
                            state.attrs["检测结果综合-4.检测总数"] = str(int(state.attrs["检测结果综合-4.检测总数"]) + delta)
                    elif state.bump_on_get:
                        state.attrs["检测结果综合-4.检测总数"] = str(int(state.attrs["检测结果综合-4.检测总数"]) + 1)
                vals = [state.attrs.get(n) for n in names]
                self._send(200, json.dumps({"attrNames": names, "attrVals": vals}).encode("utf-8"))
            elif route == "set-attributes":
                if state.set_response.strip().upper() == "OK":
                    for k, v in zip(req.get("attrNames", []), req.get("attrVals", [])):
                        state.attrs[k] = v
                self._send(200, state.set_response.encode("utf-8"))
            elif route == "get-component-image":
                if state.empty_image:
                    if state.log_on_empty_image is not None:
                        with open(state.log_on_empty_image, "ab") as lf:
                            lf.write("WebApi_GetAttrImg:属性(输出图像)图像数据为空\n".encode("gbk"))
                    payload = {"attrNames": [], "imgWidth": [], "imgHeight": [], "imgType": [], "imgData": []}
                else:
                    names = req.get("attrNames", [])
                    payload = {
                        "attrNames": names,
                        "imgWidth": [32 for _ in names],
                        "imgHeight": [24 for _ in names],
                        "imgType": ["jpg" for _ in names],
                        "imgData": [base64.b64encode(state.jpg).decode("ascii") for _ in names],
                    }
                self._send(200, json.dumps(payload).encode("utf-8"))
            elif route == "execute-cmd-json":
                self._send(200, json.dumps(state.cmd_result).encode("utf-8"))
            else:
                self._send(404, b"not found")

        def _send(self, code: int, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class XmlStoreContractTests(unittest.TestCase):
    def test_blank_and_recalc_verify_len(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "blank.xml"
            doc = xs.ProjectDocument.blank(p)
            res = doc.commit(apply=True, backup_root=Path(tmp) / "bak")
            self.assertTrue(res["applied"])
            text = xs.read_text(p)
            rep = xs.validate_text(text, strict=True)
            self.assertTrue(rep.ok)
            self.assertEqual(rep.stats["verify_stored"], rep.stats["verify_calc"])

    def test_line_points_validation_rejects_bad_geometry(self) -> None:
        self.assertEqual(xs.check_line_points("2,(10,20),(100,20),"), "2,(10,20),(100,20),")
        self.assertEqual(xs.check_line_points("4,(10,20),(50,20),(50,80),(100,80),"), "4,(10,20),(50,20),(50,80),(100,80),")
        with self.assertRaises(ValidationError):
            xs.check_line_points("2,(10,20),(100,30),")  # diagonal
        with self.assertRaises(ValidationError):
            xs.check_line_points("4,(10,20),(80,20),(40,20),(100,20),")  # horizontal foldback left
        with self.assertRaises(ValidationError):
            xs.check_line_points("2,(100,20),(10,20),")  # right-to-left

    def test_baseline_conflict_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "proj.xml"
            xs.ProjectDocument.blank(p).commit(apply=True, backup_root=Path(tmp) / "bak")
            doc = xs.ProjectDocument.open(p)
            doc.set_component_prop("组件管理器", "用户注释", "new_note")
            # Simulate external modification before commit
            modified = xs.recalc_verify_len(xs.set_prop(xs.read_text(p), "用户注释", "external"))
            xs.atomic_write_bytes(p, modified.encode("utf-8"))
            with self.assertRaises(ConflictError):
                doc.commit(apply=True, backup_root=Path(tmp) / "bak")

    def test_set_link_attr_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "proj.xml"
            xs.ProjectDocument.blank(p).commit(apply=True, backup_root=Path(tmp) / "bak")
            doc = xs.ProjectDocument.open(p)
            doc.set_link("组件管理器", "产品型号", "组件管理器.当前时间")
            res = doc.commit(apply=True, backup_root=Path(tmp) / "bak")
            self.assertTrue(res["applied"])
            self.assertIn("<LinkAttr>组件管理器.当前时间</LinkAttr>", xs.read_text(p))


class CliEnvelopeTests(unittest.TestCase):
    def test_json_parse_error_emits_single_json_object(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "vision_cli", "project", "validate", "--json"],
            cwd=str(HARNESS_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["phase"], "parse")


class HostClientAndRuntimeTests(unittest.TestCase):
    def test_strict_component_info_rejects_mismatched_columns_and_duplicates(self) -> None:
        state = _StubState()
        state.info_payload = {
            "attrNames": ["a", "a"],
            "attrVals": ["1", "2"],
            "attrTypes": [1, 1],
            "attrRanges": ["", ""],
        }
        server = _start_stub_server(state)
        try:
            base = f"http://127.0.0.1:{server.server_port}/mvp/"
            with self.assertRaises(hc.RuntimeFailure):
                hc.get_component_info(base, "颜色统计工具-5")
        finally:
            server.shutdown()
            server.server_close()

    def test_set_attributes_strict_and_readback(self) -> None:
        state = _StubState()
        server = _start_stub_server(state)
        try:
            base = f"http://127.0.0.1:{server.server_port}/mvp/"
            with self.assertRaises(ValidationError):
                hc.set_attributes_verified(base, [("颜色统计工具-5.模式", "Z")], strict=True)
            res = hc.set_attributes_verified(base, [("颜色统计工具-5.区域位置", "(1,2),(30,40)")], strict=True)
            self.assertEqual(res["writes"][0]["readback"], "(1,2),(30,40)")

            state.set_response = "REJECTED"
            with self.assertRaises(ValidationError):
                hc.set_attributes_verified(base, [("颜色统计工具-5.区域位置", "(2,2),(20,20)")], strict=True)
        finally:
            server.shutdown()
            server.server_close()

    def test_snap_counter_sync_and_missing_attr_failures(self) -> None:
        state = _StubState()
        state.bump_on_get = True
        server = _start_stub_server(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = RuntimeConfig.load(state_dir=tmp)
                base = f"http://127.0.0.1:{server.server_port}/mvp/"
                out_img = Path(tmp) / "out.jpg"
                state.attrs["颜色统计工具-5.输出图像"] = "ok"
                # Wait without bump fails when bump_on_get is False
                state.bump_on_get = False
                with self.assertRaises(ValidationError) as ctx:
                    rt_dom.snap(
                        cfg,
                        "颜色统计工具-5",
                        attrs=["实际均值"],
                        wait=0.25,
                        sync_comp="检测结果综合-4",
                        url=base,
                    )
                self.assertEqual(ctx.exception.details["failure"]["reason"], "no_counter_change")

                # Cached read at wait=0.0 labels tier cleanly
                state.bump_on_get = False
                res = rt_dom.snap(
                    cfg,
                    "颜色统计工具-5",
                    attrs=["实际均值"],
                    wait=0.0,
                    out=str(out_img),
                    url=base,
                )
                self.assertEqual(res.returncode, 0)
                self.assertTrue(out_img.is_file())
                self.assertEqual(res.data["frame_identity"]["tier"], "cached_read")
                self.assertEqual(res.data["frame_identity"]["kind"], "cached")
                self.assertFalse(res.data["frame_identity"]["native"])

                # wait > 0 with single counter advance -> capture_window_stable + derived id
                state.bump_on_get = False
                state.bump_schedule = [0, 1, 0]
                res_w = rt_dom.snap(
                    cfg,
                    "颜色统计工具-5",
                    attrs=["实际均值"],
                    wait=0.5,
                    sync_comp="检测结果综合-4",
                    out=str(out_img),
                    url=base,
                )
                self.assertEqual(res_w.data["frame_identity"]["tier"], "capture_window_stable")
                self.assertEqual(res_w.data["frame_identity"]["kind"], "derived")
                self.assertEqual(res_w.data["frame_identity"]["primary_delta"], 1)
                self.assertEqual(res_w.data["frame_identity"]["confidence"], "high")

                # Optional native frame ID probe upgrades to native_verified when present
                state.info_payload["attrNames"].append("帧序号")
                state.info_payload["attrVals"].append("77")
                state.info_payload["attrTypes"].append(1)
                state.info_payload["attrRanges"].append("")
                state.attrs["颜色统计工具-5.帧序号"] = "77"
                state.bump_schedule = [0, 1, 0]
                res_nat = rt_dom.snap(
                    cfg,
                    "颜色统计工具-5",
                    attrs=["实际均值"],
                    wait=0.5,
                    sync_comp="检测结果综合-4",
                    out=str(out_img),
                    url=base,
                )
                self.assertTrue(res_nat.data["frame_identity"]["native"])
                self.assertEqual(res_nat.data["frame_identity"]["tier"], "native_verified")
                self.assertEqual(res_nat.data["frame_identity"]["native_id"], "77")

                # Empty image auto-extracts GetAttrImg reason from GBK platform log
                import time as _t
                bin_dir = Path(tmp) / "fake_bin"
                (bin_dir / "log").mkdir(parents=True)
                log_file = bin_dir / "log" / f"{_t.strftime('%Y%m%d')}.log"
                log_file.write_bytes("ok\n".encode("gbk"))
                cfg_log = RuntimeConfig.load(bin_dir=bin_dir, project_dir=tmp, state_dir=tmp)
                state.empty_image = True
                state.log_on_empty_image = log_file
                with self.assertRaises(ValidationError) as ctx_empty:
                    rt_dom.snap(cfg_log, "颜色统计工具-5", attrs=["实际均值"], out=str(out_img), url=base)
                self.assertTrue(ctx_empty.exception.details["image_diagnostics"]["log_reasons"])

                # execute-cmd-json double JSON decoding
                cmd_out = rt_dom.attr_cmd(cfg, '{"cmd":"test"}', url=base)
                self.assertEqual(cmd_out.data["result"], {"status": "ok", "code": 42})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
