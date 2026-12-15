"""Tests for Agent-ready CLI commands (onboard, blueprint-apply/export, attr checkpoint/rollback, script scaffold/bench, buffer collage, --min-json, stdin & auto-daemon)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from vision_cli import cli
from vision_cli import template_mem as tm
from vision_cli import xml_store as xs
from vision_cli.buffer_store import RingBufferStore
from vision_cli.config import HARNESS_ROOT, RuntimeConfig
from vision_cli.domains import buffer as buf_dom
from vision_cli.domains import onboard as onboard_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import runtime as rt_dom
from vision_cli.domains import script as script_dom

_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb00430003020202020203"
    "0202020303030304060404040404080606050609080a0a090809090a0c0f0c0a"
    "0b0e0b09090d110d0e0f101011100a0c12131210130f101010ffc0000b080001"
    "000101011100ffc40014000100000000000000000000000000000009ffc40014"
    "100100000000000000000000000000000000ffda0008010100003f00d2cf20ffd9"
)


def _make_cfg(tmp: Path) -> RuntimeConfig:
    proj_dir = tmp / "projects"
    state_dir = tmp / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(project_dir=proj_dir, state_dir=state_dir)


class _StubAttrServer:
    def __init__(self) -> None:
        self.attrs = {
            "组件管理器.当前工程名称": "TuneProj",
            "检测器-3.阈值": "120",
            "检测器-3.得分下限": "65.5",
            "检测器-3.处理帧数": "99",
            "检测器-3.输出图像": "",
        }
        self.server: ThreadingHTTPServer | None = None
        self.base_url: str = ""

    def __enter__(self) -> "_StubAttrServer":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def _send(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if self.path == "/mvp/get-components-list":
                    self._send(200, "application/json", json.dumps({"compNames": ["组件管理器", "检测器-3"]}).encode("utf-8"))
                    return
                if self.path == "/mvp/get-attributes":
                    names = list(req.get("attrNames") or [])
                    vals = [stub.attrs.get(n, "") for n in names]
                    self._send(200, "application/json", json.dumps({"attrNames": names, "attrVals": vals}, ensure_ascii=False).encode("utf-8"))
                    return
                if self.path == "/mvp/get-component-info":
                    self._send(
                        200,
                        "application/json",
                        json.dumps({
                            "attrNames": ["阈值", "得分下限", "处理帧数", "输出图像"],
                            "attrVals": [stub.attrs["检测器-3.阈值"], stub.attrs["检测器-3.得分下限"], stub.attrs["检测器-3.处理帧数"], ""],
                            "attrTypes": [1, 3, 1, 10],
                            "attrRanges": ["", "", "", ""],
                        }, ensure_ascii=False).encode("utf-8"),
                    )
                    return
                if self.path == "/mvp/set-attributes":
                    names = list(req.get("attrNames") or [])
                    vals = list(req.get("attrVals") or [])
                    for k, v in zip(names, vals):
                        stub.attrs[k] = str(v)
                    self._send(200, "text/plain", b"OK")
                    return
                self._send(404, "text/plain", b"not found")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        self.server = srv
        self.base_url = f"http://127.0.0.1:{srv.server_address[1]}/mvp/"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class AgentReadyCliTests(unittest.TestCase):
    def test_onboard_and_recipe_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            ob = onboard_dom.onboard(cfg, task="collect", project="DemoProj", compact=True)
            self.assertEqual(ob.returncode, 0)
            self.assertIn("collect", ob.data["recipes"])
            self.assertIn("DemoProj", "\n".join(ob.data["recipes"]["collect"]["steps"]))
            self.assertGreater(len(ob.data["hard_rules"]), 0)

            rcp = onboard_dom.recipe(cfg, "script", project="BoardProj")
            self.assertEqual(rcp.returncode, 0)
            steps_joined = "\n".join(rcp.data["steps"])
            self.assertIn("tool add BoardProj", steps_joined)
            self.assertIn("comp add BoardProj C语言脚本组件", steps_joined)

    def test_blueprint_apply_and_export_roundtrip_and_buffer_collage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)

            # Seed an isolated template XML using real Com_dll donor templates if present in bin_dir
            bp_spec = {
                "project": "BlueprintDemo",
                "ensure_webapi": True,
                "webapi_port": 8090,
                "nodes": [
                    {"alias": "cam", "type": "虚拟相机设备"},
                    {
                        "alias": "det",
                        "type": "图像检测器",
                        "tools": [{"alias": "stat", "type": "颜色统计工具"}],
                    },
                ],
                "edges": [
                    {"source": "cam:图像发送槽", "target": "det:图像接收槽", "slot_type": "1"}
                ],
            }
            spec_file = root / "bp.json"
            spec_file.write_text(json.dumps(bp_spec, ensure_ascii=False), encoding="utf-8")

            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                applied = proj_dom.project_blueprint_apply(cfg, spec_file=str(spec_file), apply=True)
            self.assertEqual(applied.returncode, 0)
            self.assertTrue(applied.data["applied"])
            self.assertIn("cam", applied.data["instance_map"])
            self.assertIn("det", applied.data["instance_map"])
            self.assertIn("stat", applied.data["instance_map"])

            exported = proj_dom.project_blueprint_export(cfg, "BlueprintDemo")
            self.assertEqual(exported.returncode, 0)
            bp_out = exported.data["blueprint"]
            node_types = {n["type"] for n in bp_out["nodes"]}
            self.assertEqual(node_types, {"虚拟相机设备", "图像检测器"})
            self.assertEqual(len(bp_out["edges"]), 1)

            # Test buffer collage generation
            store = RingBufferStore(cfg, "BlueprintDemo")
            for idx, st in enumerate(["ok", "ng", "unknown", "ng", "ok"], start=1):
                store.ingest(image_bytes_data=_TINY_JPEG, image_ext=".jpg", status=st, pinned=(idx == 2), source_sequence=idx)
            col = buf_dom.buffer_collage(cfg, "BlueprintDemo", limit=5, cols=3, cell_width=120, cell_height=90)
            self.assertEqual(col.returncode, 0)
            collage_path = Path(col.data["path"])
            self.assertTrue(collage_path.is_file())
            with Image.open(collage_path) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(col.data["cols"], 3)
                self.assertEqual(col.data["rows"], 2)

    def test_attr_checkpoint_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            with _StubAttrServer() as stub:
                cp = rt_dom.attr_checkpoint(cfg, ["检测器-3"], name="pre_tune", url=stub.base_url)
                self.assertEqual(cp.returncode, 0)
                self.assertIn("检测器-3.阈值", cp.data["attrs"])
                self.assertNotIn("检测器-3.处理帧数", cp.data["attrs"])
                self.assertNotIn("检测器-3.输出图像", cp.data["attrs"])

                # Mutate attrs to degraded values, then rollback
                rt_dom.attr_set(cfg, ["检测器-3.阈值=210", "检测器-3.得分下限=99.0"], strict=True, url=stub.base_url)
                self.assertEqual(stub.attrs["检测器-3.阈值"], "210")

                rb = rt_dom.attr_rollback(cfg, cp.data["checkpoint_id"], strict=True, url=stub.base_url)
                self.assertEqual(rb.returncode, 0)
                self.assertEqual(stub.attrs["检测器-3.阈值"], "120")
                self.assertEqual(stub.attrs["检测器-3.得分下限"], "65.5")

    def test_script_scaffold_and_bench_with_real_mvpscripttest_if_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            proj_xml = cfg.project_dir / "sc_proj.xml"
            proj_xml.write_text(xs.ProjectDocument.blank(proj_xml).text, encoding="utf-8")

            mvpscript_exe = cfg.bin_dir / "MVPScriptTest.exe"
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                if mvpscript_exe.is_file():
                    res = script_dom.script_scaffold(cfg, "sc_proj", "starter.c", mode="tool", apply=True)
                    self.assertEqual(res.returncode, 0, res.text)
                    self.assertEqual(res.data["target_type"], "C语言脚本对象")
                    self.assertTrue(res.data["compile_check"]["compile_ok"])
                    flow_res = script_dom.script_scaffold(cfg, "sc_proj", "flow_node.c", mode="component", apply=True)
                    self.assertEqual(flow_res.returncode, 0, flow_res.text)
                    self.assertEqual(flow_res.data["target_type"], "C语言脚本组件")
                    self.assertIn("comp add sc_proj C语言脚本组件", flow_res.data["next_attach_cmd"])
                    bench = script_dom.script_bench(
                        cfg,
                        "starter.c",
                        project="sc_proj",
                        sweep="二值阈值=100,180",
                    )
                    self.assertEqual(bench.returncode, 0, bench.text)
                    self.assertEqual(bench.data["passed_count"], 2)
                else:
                    ok_proc = SimpleNamespace(
                        returncode=0,
                        stdout=b"[Step 1] Compilation OK\n[Step 2] Relocation OK\n",
                        stderr=b"",
                    )
                    with mock.patch("subprocess.run", return_value=ok_proc):
                        res = script_dom.script_scaffold(cfg, "sc_proj", "starter.c", mode="component", apply=True)
                        self.assertEqual(res.returncode, 0)

                # Verify add_component sanitizes stale donor <组件源代码文件> on C语言脚本组件
                donor_xml = xs.recalc_verify_len(
                    '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                    + xs._BLANK_MANAGER
                    + '<Component name="C语言脚本组件" type="1"><创建的组件 type="1"><Val>C语言脚本组件-9;</Val></创建的组件></Component>\r\n'
                    + '<Component name="C语言脚本组件-9" type="2"><区域位置 type="1"><Val>(10,10),(120,140)</Val></区域位置>'
                    + '<组件源代码文件 type="6"><Val>C语言脚本组件-9.c</Val></组件源代码文件></Component>\r\n'
                )
                doc = xs.ProjectDocument.open(proj_xml)
                added_comp = doc.add_component("C语言脚本组件", from_text=donor_xml)
                src_prop = xs.get_prop(xs.own_text(doc._comps()[added_comp]), "组件源代码文件")
                self.assertEqual(src_prop, "")

    def test_template_mem_shape_mask_ncc_multiframe_and_attach(self) -> None:
        from PIL import ImageDraw
        from vision_cli.domains import algo as algo_dom
        from vision_cli.errors import ValidationError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)

            # Build synthetic 80x60 frames: clean rectangular chip at shifted offsets
            img1_path = root / "f1.bmp"
            img2_path = root / "f2.bmp"
            mask_path = root / "mask.png"

            base = Image.new("L", (80, 60), 30)
            ImageDraw.Draw(base).rectangle([20, 15, 59, 44], fill=210)
            base.save(img1_path)

            shifted = Image.new("L", (80, 60), 35)
            ImageDraw.Draw(shifted).rectangle([22, 16, 61, 45], fill=215)
            shifted.save(img2_path)

            msk = Image.new("L", (80, 60), 0)
            ImageDraw.Draw(msk).rectangle([20, 15, 59, 44], fill=255)
            msk.save(mask_path)

            # 1. Shape template with explicit mask & crop
            shape_mem = root / "shape.mem"
            s_res = algo_dom.algo_template_make(
                cfg,
                mode="shape",
                images=[str(img1_path)],
                mask=str(mask_path),
                bbox="15,10,65,50",
                out=str(shape_mem),
            )
            self.assertEqual(s_res.returncode, 0)
            self.assertEqual(s_res.data["width"], 50)
            self.assertEqual(s_res.data["height"], 40)
            self.assertEqual(s_res.data["xml_val_bytes"], 104 + 2 * 50 * 40)
            self.assertEqual(s_res.data["mem_bytes"], s_res.data["xml_val_bytes"] + 256)
            self.assertEqual(s_res.data["mask_active_pixels"], 40 * 30)

            insp = algo_dom.algo_template_inspect(
                cfg,
                str(shape_mem),
                export_image=str(root / "exp_img.png"),
                export_mask=str(root / "exp_mask.png"),
            )
            self.assertTrue(insp.data["verify_len_ok"])
            self.assertEqual(insp.data["mode"], "shape")
            self.assertTrue((root / "exp_img.png").is_file())
            self.assertTrue((root / "exp_mask.png").is_file())

            # 2. Multi-frame NCC aligned average + denoise recovers (dx=-2, dy=-1)
            ncc_mem = root / "ncc.mem"
            n_res = algo_dom.algo_template_make(
                cfg,
                mode="ncc",
                images=[str(img1_path), str(img2_path)],
                bbox="15,10,65,50",
                align_shift=5,
                denoise=0.5,
                out=str(ncc_mem),
            )
            self.assertEqual(n_res.returncode, 0)
            self.assertEqual(n_res.data["frame_count"], 2)
            self.assertEqual(n_res.data["alignments"][1]["dx"], -2)
            self.assertEqual(n_res.data["alignments"][1]["dy"], -1)
            self.assertEqual(n_res.data["xml_val_bytes"], 104 + 50 * 40)

            # 3. Attach into project XML + companion directory, verifying mode safety check
            proj_xml = cfg.project_dir / "MemAttachProj.xml"
            proj_xml.write_text(
                xs.recalc_verify_len(
                    '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                    + xs._BLANK_MANAGER
                    + '<Component name="形状匹配工具" type="2"><创建的组件 type="1"><Val>形状匹配工具-4;</Val></创建的组件></Component>\r\n'
                    + '<Component name="形状匹配工具-4" type="2"><区域位置 type="1"><Val>(0,0),(80,60)</Val></区域位置>'
                    + '<模板列表 type="1"><Val></Val></模板列表><模板个数 type="1"><Val>0</Val></模板个数></Component>\r\n'
                ),
                encoding="utf-8",
            )
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                with self.assertRaises(ValidationError):
                    tm.attach_mem_to_project(cfg, "MemAttachProj", "形状匹配工具-4", ncc_mem, apply=True)
                attached = algo_dom.algo_template_attach(
                    cfg, "MemAttachProj", "形状匹配工具-4", str(shape_mem), apply=True
                )
            self.assertEqual(attached.returncode, 0)
            self.assertTrue(Path(attached.data["dest_mem"]).is_file())
            reloaded = xs.read_text(proj_xml)
            self.assertIn(f"<Val>{s_res.data['xml_val_bytes']}</Val>", reloaded)

    def test_token_ux_flags_min_json_crop_scale_and_stdin(self) -> None:
        from vision_cli.domains import algo as algo_dom
        from vision_cli.domains import diagnose as diag_dom
        from vision_cli.domains import skill as skill_dom

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)

            # 1. --min-json emits single-line compact JSON, preserves False/0 and top-level envelope keys,
            #    and strips None/""/[]/{} inside data.
            buf = io.StringIO()
            with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                with contextlib.redirect_stdout(buf):
                    rc = cli.main([
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "onboard", "--lite", "--min-json",
                    ])
            self.assertEqual(rc, 0)
            raw_out = buf.getvalue().strip()
            self.assertNotIn("\n", raw_out)
            self.assertNotIn(": ", raw_out)
            env = json.loads(raw_out)
            for req_key in ("ok", "returncode", "operation", "phase", "data", "error"):
                self.assertIn(req_key, env)
            self.assertIs(env["data"]["host_running"], False)
            self.assertEqual(env["data"]["collector_count"], 0)
            self.assertLess(len(raw_out), 600)
            self.assertNotIn("recipes", env["data"])
            self.assertNotIn("rules", env["data"])

            # 3. skill list --compact omits index_markdown; names-only & ready-only filters
            sk = skill_dom.skill_list(cfg, compact=True)
            self.assertNotIn("index_markdown", sk.data)
            self.assertTrue(sk.data["topics"])

            algo_names = algo_dom.algo_list(cfg, names_only=True)
            self.assertIn("names", algo_names.data)
            self.assertIsInstance(algo_names.data["names"], list)
            self.assertNotIn("algos", algo_names.data)

            buf_cat = io.StringIO()
            with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                with contextlib.redirect_stdout(buf_cat):
                    rc_cat = cli.main([
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "catalog", "list", "--ready-only", "--names-only", "--min-json",
                    ])
            self.assertEqual(rc_cat, 0)
            cat_env = json.loads(buf_cat.getvalue().strip())
            self.assertIn("names", cat_env["data"])
            self.assertNotIn("types", cat_env["data"])

            # 4. Stdin workflows: blueprint-apply --spec -, project sync --plan -, script write --from-stdin
            bp_spec = {
                "project": "StdinProj",
                "overwrite": True,
                "components": [
                    {"id": "src", "type": "本地图像", "name": "本地图像-1"},
                    {"id": "cs", "type": "C语言脚本组件", "name": "脚本-2", "depends_on": ["src"]},
                ],
                "routes": [{"from": "src", "to": "cs", "attr": "输出图像"}],
            }
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                buf_bp = io.StringIO()
                with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                    with mock.patch("sys.stdin", io.StringIO(json.dumps(bp_spec))):
                        with contextlib.redirect_stdout(buf_bp):
                            rc_bp = cli.main([
                                "--project-dir", str(cfg.project_dir),
                                "--state-dir", str(cfg.state_dir),
                                "project", "blueprint-apply", "--spec", "-", "--apply", "--min-json",
                            ])
                self.assertEqual(rc_bp, 0)
                bp_env = json.loads(buf_bp.getvalue().strip())
                self.assertTrue(bp_env["data"]["applied"])
                self.assertIn("actions_count", bp_env["data"])
                self.assertNotIn("actions", bp_env["data"])

                # Verbose flag expands actions when requested even on --apply
                bp_verb = proj_dom.project_blueprint_apply(
                    cfg,
                    spec_json=json.dumps(bp_spec),
                    project_override="StdinProjVerbose",
                    apply=True,
                    verbose=True,
                )
                self.assertIn("actions", bp_verb.data)

                # project sync --plan -
                sync_plan = {"actions": [{"op": "attr_set", "comp": "本地图像-1", "attr": "循环读取", "value": "1"}]}
                with mock.patch("sys.stdin", io.StringIO(json.dumps(sync_plan))):
                    sync_res = proj_dom.project_sync(cfg, "StdinProj", plan_file="-", apply=True)
                self.assertEqual(sync_res.returncode, 0)
                self.assertIn("actions_count", sync_res.data)
                self.assertNotIn("actions", sync_res.data)

                # script write --from-stdin
                with mock.patch("sys.stdin", io.StringIO("int main() { return 0; }\n")):
                    sc_res = script_dom.script_write(
                        cfg, "StdinProj", "stdin_test.c", from_stdin=True, verify=False, apply=True
                    )
                self.assertEqual(sc_res.returncode, 0)
                self.assertTrue((cfg.project_dir / "StdinProj" / "stdin_test.c").is_file())

            # 5. diagnose --compact --errors-only omits metadata blocks
            diag = diag_dom.diagnose_project(cfg, "StdinProj", compact=True, errors_only=True)
            self.assertNotIn("monitor_profile", diag.data)
            self.assertNotIn("qapp_bindings", diag.data)
            self.assertNotIn("triage_rules", diag.data)

            # 6. snap --crop x1,y1,x2,y2 --scale 0.5 & attr cmd - via stub HTTP server
            import base64

            jpg_buf = io.BytesIO()
            Image.new("RGB", (40, 30), (120, 180, 200)).save(jpg_buf, format="JPEG")
            jpg_b64 = base64.b64encode(jpg_buf.getvalue()).decode("ascii")

            class _SnapCmdHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                    return

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if self.path.endswith("/get-component-info"):
                        raw_resp = json.dumps({
                            "attrNames": ["输出图像"],
                            "attrVals": [""],
                            "attrTypes": ["103"],
                            "attrRanges": [""],
                            "compDescribe": "src",
                        }).encode("utf-8")
                    elif self.path.endswith("/get-attributes"):
                        raw_resp = json.dumps({"attrVals": ["1" for _ in body.get("attrNames", [])]}).encode("utf-8")
                    elif self.path.endswith("/get-component-image"):
                        raw_resp = json.dumps({
                            "attrNames": ["本地图像-1.输出图像"],
                            "imgWidth": [40],
                            "imgHeight": [30],
                            "imgData": [jpg_b64],
                            "imgType": ["jpg"],
                        }).encode("utf-8")
                    elif self.path.endswith("/execute-cmd-json"):
                        raw_resp = json.dumps({"echo": body.get("cmdJson"), "ok": True}).encode("utf-8")
                    else:
                        raw_resp = json.dumps({"result": 0}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_resp)))
                    self.end_headers()
                    self.wfile.write(raw_resp)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _SnapCmdHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}/mvp/"
                snap_out = root / "cropped_snap.jpg"
                snap_res = rt_dom.snap(
                    cfg,
                    "本地图像-1",
                    image_attr="输出图像",
                    out=str(snap_out),
                    crop="4,4,20,20",
                    scale=0.5,
                    url=base_url,
                )
                self.assertEqual(snap_res.returncode, 0)
                self.assertEqual(snap_res.data["image"]["width"], 8)
                self.assertEqual(snap_res.data["image"]["height"], 8)
                self.assertEqual(snap_res.data["image"]["transform"]["scale"], 0.5)

                with mock.patch("sys.stdin", io.StringIO('{"cmd": "ping", "n": 1}')):
                    cmd_res = rt_dom.attr_cmd(cfg, "-", url=base_url)
                self.assertEqual(cmd_res.returncode, 0)
                self.assertTrue(cmd_res.data["result"]["ok"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_transparent_auto_daemon_local_bypass_and_stdin_rpc(self) -> None:
        from vision_cli.daemon import VcliDaemonServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            srv = VcliDaemonServer(cfg)
            srv.start()
            try:
                self.assertEqual(srv._rpc_count, 0)

                # 1. Without --via-daemon, CLI auto-detects running daemon and routes via RPC
                buf_auto = io.StringIO()
                with contextlib.redirect_stdout(buf_auto):
                    rc1 = cli.main([
                        "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "onboard", "--lite", "--min-json",
                    ])
                self.assertEqual(rc1, 0)
                self.assertEqual(srv._rpc_count, 1)
                self.assertTrue(json.loads(buf_auto.getvalue().strip())["ok"])

                # 2. --local explicitly bypasses the running daemon
                buf_local = io.StringIO()
                with contextlib.redirect_stdout(buf_local):
                    rc2 = cli.main([
                        "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "--local", "onboard", "--lite", "--min-json",
                    ])
                self.assertEqual(rc2, 0)
                self.assertEqual(srv._rpc_count, 1)

                # 3. Piped stdin (`--spec -`) works transparently across auto-daemon RPC
                bp_spec = {
                    "project": "DaemonStdinProj",
                    "components": [{"id": "src", "type": "本地图像", "name": "本地图像-1"}],
                }
                buf_stdin = io.StringIO()
                with mock.patch("sys.stdin", io.StringIO(json.dumps(bp_spec))):
                    with contextlib.redirect_stdout(buf_stdin):
                        rc3 = cli.main([
                            "--bin-dir", str(cfg.bin_dir),
                            "--project-dir", str(cfg.project_dir),
                            "--state-dir", str(cfg.state_dir),
                            "project", "blueprint-apply", "--spec", "-", "--min-json",
                        ])
                self.assertEqual(rc3, 0)
                self.assertEqual(srv._rpc_count, 2)
                res3 = json.loads(buf_stdin.getvalue().strip())
                self.assertTrue(res3["ok"])
                self.assertEqual(res3["data"]["project"], "DaemonStdinProj")
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
