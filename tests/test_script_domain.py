"""Unit tests for vision_cli.domains.script and policy integration."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import cli, errors as cli_err, xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import comp as comp_dom, host as host_dom, script as script_dom  # noqa: E402


def _make_script_env(root: Path) -> tuple[RuntimeConfig, Path]:
    bin_dir = root / "bin"
    proj_dir = bin_dir / "Project"
    com_dir = bin_dir / "Com_dll"
    state_dir = root / "state"
    bin_dir.mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    com_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "MVPScriptTest.exe"
    exe.write_bytes(b"MZ")
    cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)
    return cfg, exe


class ScriptDomainTests(unittest.TestCase):
    def test_script_list_and_read_gbk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            c1 = cfg.com_dll_dir / "demo_com.c"
            c1.write_bytes("/* 中文注释 */\nint main(){return 0;}\n".encode("gbk"))
            c2 = cfg.project_dir / "board" / "pin_pitch.c"
            c2.parent.mkdir(parents=True, exist_ok=True)
            c2.write_bytes("/* 管脚间距 */\nvoid main(){}\n".encode("gbk"))

            listed = script_dom.script_list(cfg)
            self.assertEqual(listed.data["count"], 2)

            filtered = script_dom.script_list(cfg, project="board")
            self.assertEqual(len(filtered.data["project_scripts"]), 1)
            self.assertEqual(filtered.data["project_scripts"][0]["encoding"], "gbk")

            read_res = script_dom.script_read(cfg, "pin_pitch.c", project="board", tail=1)
            self.assertEqual(read_res.data["encoding"], "gbk")
            self.assertEqual(read_res.data["lines"], ["void main(){}"])

    def test_script_test_parses_mixed_encoding_and_collects_project_attrs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe = _make_script_env(Path(tmp))
            c_path = cfg.project_dir / "board" / "pin_pitch.c"
            c_path.parent.mkdir(parents=True, exist_ok=True)
            c_path.write_bytes("/* pin pitch */\n".encode("gbk"))

            raw_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="管脚间距计算-11" type="2">\r\n'
                + '<组件源代码文件 type="6">\r\n<Val>pin_pitch.c</Val>\r\n</组件源代码文件>\r\n'
                + '<源斑点组件 type="6">\r\n<Val>管脚斑点提取-10</Val>\r\n</源斑点组件>\r\n'
                + '<期望单排管脚数 type="1">\r\n<Val>14</Val>\r\n</期望单排管脚数>\r\n'
                + '</Component>\r\n'
                + '<Component name="管脚斑点提取-10" type="2">\r\n'
                + '<最小斑点个数 type="1">\r\n<Val>20</Val>\r\n</最小斑点个数>\r\n'
                + '</Component>\r\n'
            )
            (cfg.project_dir / "board.xml").write_text(raw_xml, encoding="utf-8")

            mixed_stdout = (
                b"[Step 1] Compiling...\n"
                b"[Step 1] Compilation OK\n"
                b"[Step 2] Relocating...\n"
                b"[Step 2] Relocation OK\n"
                b"[Callbacks found]\n"
                b"  main            : YES\n"
                b"  OnImageProc     : YES\n"
                + "[API] AddAttribute: 有效管脚总数 (type=1, group=输出结果)\n".encode("utf-8")
                + "[API] SetAttrVal: 检测结果 = 通过\n".encode("gbk")
                + b"[Step 8] OnImageProc(100x100, new 3-arg REGION_HANDLE API)\n"
                b"  returned: true (pass)\n"
            )
            captured_cmd: list[str] = []
            captured_cwd: list[str] = []

            def fake_run(cmd, cwd=None, capture_output=True, timeout=15.0, check=False):
                captured_cmd.extend(cmd)
                captured_cwd.append(cwd)
                return SimpleNamespace(returncode=0, stdout=mixed_stdout, stderr=b"")

            with mock.patch("subprocess.run", side_effect=fake_run):
                res = script_dom.script_test(
                    cfg,
                    "pin_pitch.c",
                    project="board",
                    attrs=["管脚斑点提取-10.最小斑点个数=28", "额外键=值"],
                    timeout=10.0,
                )

            self.assertEqual(res.returncode, 0)
            self.assertEqual(Path(captured_cwd[0]), cfg.bin_dir)
            self.assertEqual(captured_cmd[0], str(exe))
            self.assertEqual(captured_cmd[1], str(c_path.resolve()))
            self.assertIn("管脚斑点提取-10.最小斑点个数=28", captured_cmd)
            self.assertIn("管脚间距计算-11.期望单排管脚数=14", captured_cmd)
            self.assertIn("额外键=值", captured_cmd)
            self.assertTrue(res.data["compile_ok"])
            self.assertTrue(res.data["relocate_ok"])
            self.assertTrue(res.data["on_image_proc_passed"])
            self.assertEqual(res.data["callbacks"], {"main": True, "OnImageProc": True})
            self.assertIn("[API] SetAttrVal: 检测结果 = 通过", res.data["output_lines"])

    def test_script_test_compile_failure_returns_nonzero_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            c_path = cfg.com_dll_dir / "bad.c"
            c_path.write_text("int broken(", encoding="utf-8")

            proc = SimpleNamespace(
                returncode=1,
                stdout=b"[Step 1] Compiling...\nbad.c:1: error: ')' expected\nCompilation FAILED\n",
                stderr=b"",
            )
            with mock.patch("subprocess.run", return_value=proc), mock.patch("sys.stdout"):
                rc = cli.main(
                    [
                        "script",
                        "test",
                        "bad.c",
                        "--bin-dir",
                        str(cfg.bin_dir),
                        "--project-dir",
                        str(cfg.project_dir),
                        "--state-dir",
                        str(cfg.state_dir),
                        "--no-elevate",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 1)

    def test_script_test_compact_trims_verbose_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            c_path = cfg.com_dll_dir / "ok.c"
            c_path.write_text("void main(){}\n", encoding="utf-8")
            proc = SimpleNamespace(
                returncode=0,
                stdout=(
                    b"[Step 1] Compilation OK\n[Step 2] Relocation OK\n"
                    b"[MVP] [pin_pitch] pins=28 ok=1\n"
                ),
                stderr=b"",
            )
            with mock.patch("subprocess.run", return_value=proc):
                res = script_dom.script_test(cfg, "ok.c", compact=True)
            self.assertEqual(res.returncode, 0)
            self.assertNotIn("output_lines", res.data)
            self.assertNotIn("attributes_after_init", res.data)
            self.assertEqual(res.data["mvp_logs"], ["[MVP] [pin_pitch] pins=28 ok=1"])

    def test_script_write_preview_compile_guard_gbk_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            proj_xml = cfg.project_dir / "proj_a.xml"
            proj_xml.write_text(xs.ProjectDocument.blank(proj_xml).text, encoding="utf-8")

            with self.assertRaises(cli_err.UsageError):
                script_dom.script_write(cfg, "proj_a", "../evil.c", content="void main(){}", verify=False)
            with self.assertRaises(cli_err.UsageError):
                script_dom.script_write(cfg, "proj_a", "bad.txt", content="hello", verify=False)

            bad_proc = SimpleNamespace(returncode=1, stdout=b"err.c:1: error: bad syntax\n", stderr=b"")
            with mock.patch("subprocess.run", return_value=bad_proc):
                rejected = script_dom.script_write(cfg, "proj_a", "calc.c", content="bad(", apply=True)
            self.assertEqual(rejected.returncode, 1)
            self.assertFalse((cfg.project_dir / "proj_a" / "calc.c").exists())

            ok_proc = SimpleNamespace(
                returncode=0,
                stdout=b"[Step 1] Compilation OK\n[Step 2] Relocation OK\n",
                stderr=b"",
            )
            with mock.patch("subprocess.run", return_value=ok_proc):
                prev = script_dom.script_write(cfg, "proj_a", "calc.c", content="/* 初版 */\nvoid main(){}\n", apply=False)
                self.assertFalse(prev.data["applied"])
                self.assertFalse((cfg.project_dir / "proj_a" / "calc.c").exists())

                w1 = script_dom.script_write(cfg, "proj_a", "calc.c", content="/* 初版 */\nvoid main(){}\n", apply=True)
                self.assertTrue(w1.data["applied"])
                self.assertIsNone(w1.data["backup_dir"])
                w2 = script_dom.script_write(cfg, "proj_a", "calc.c", content="/* 二版 */\nvoid main(){}\n", apply=True)
                self.assertTrue(w2.data["applied"])
                self.assertIsNotNone(w2.data["backup_dir"])
                self.assertEqual((cfg.project_dir / "proj_a" / "calc.c").read_bytes().decode("gbk"), "/* 二版 */\nvoid main(){}\n")

    def test_comp_info_surfaces_c_script_attrs_and_compact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            c_path = cfg.project_dir / "board" / "pin_pitch.c"
            c_path.parent.mkdir(parents=True, exist_ok=True)
            c_path.write_bytes(
                (
                    'void main(){\n'
                    '  ADD_ATTR_IN_GROUP("平均管脚间距", ATTRIBUT_TYPE_FLOAT, "输出结果");\n'
                    '  SET_ATTR_PROP("平均管脚间距", ATTR_PROP_OUTPUT | ATTR_PROP_READONLY);\n'
                    '  SET_ATTR_FLOAT("平均管脚间距", 0.0);\n'
                    '}\n'
                ).encode("gbk")
            )
            raw_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="管脚间距计算-11" type="2">\r\n'
                + '<用户注释 type="1">\r\n<Val>未描述</Val>\r\n</用户注释>\r\n'
                + '<组件源代码文件 type="6">\r\n<Val>pin_pitch.c</Val>\r\n</组件源代码文件>\r\n'
                + '</Component>\r\n'
            )
            (cfg.project_dir / "board.xml").write_text(raw_xml, encoding="utf-8")
            full_res = comp_dom.comp_info(cfg, "board", "管脚间距计算-11", compact=False)
            self.assertEqual(len(full_res.data["script_attributes"]), 1)
            self.assertEqual(full_res.data["script_attributes"][0]["name"], "平均管脚间距")
            self.assertTrue(full_res.data["script_attributes"][0]["readonly"])
            cmp_res = comp_dom.comp_info(cfg, "board", "管脚间距计算-11", compact=True)
            self.assertEqual([p["name"] for p in cmp_res.data["props"]], ["组件源代码文件"])

    def test_host_eval_closed_loop_stops_host_in_finally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            with (
                mock.patch("vision_cli.win_ui.start_host", return_value={"started": True, "pid": 999}),
                mock.patch("vision_cli.win_ui.stop_host", return_value={"stopped": True}) as stop_mock,
                mock.patch("vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"),
                mock.patch(
                    "vision_cli.domains.runtime.collect_frame_samples",
                    return_value={
                        "frames_collected": 3,
                        "missing": [],
                        "summary": {"numeric": {"c.x": {"mean": 22.8, "sd": 0.1, "min": 22.7, "max": 22.9, "count": 3}}, "categorical": {}},
                        "frames": [{"index": 1, "values": {"c.x": "22.8"}}],
                    },
                ),
                mock.patch("vision_cli.win_ui.read_logs", return_value={"lines": []}),
            ):
                res = host_dom.host_eval(cfg, "demo", attrs=["c.x"], frames=3, compact=True)
            stop_mock.assert_called_once()
            self.assertTrue(res.data["stopped"])
            self.assertEqual(res.data["frames_collected"], 3)
            self.assertNotIn("frames", res.data)

    def test_algo_info_marks_syntactic_only_without_dll_and_unverified_script_write_warns(self) -> None:
        from vision_cli.domains import algo as algo_dom

        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe = _make_script_env(Path(tmp))
            proj_xml = cfg.project_dir / "donor.xml"
            proj_xml.write_text(
                xs.recalc_verify_len(
                    '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                    + xs._BLANK_MANAGER
                    + '<Component name="颜色统计工具-5" type="2">\r\n<用户注释 type="1">\r\n<Val>x</Val>\r\n</用户注释>\r\n</Component>\r\n'
                ),
                encoding="utf-8",
            )
            info = algo_dom.algo_info(cfg, "颜色统计工具")
            self.assertFalse(info.data["schema_verified"])
            self.assertEqual(info.data["property_validation"], "syntactic_only")
            self.assertIn("warning", info.data)

            unv = script_dom.script_write(cfg, "donor", "raw.c", content="void main(){}", verify=False, apply=True)
            self.assertTrue(unv.data["unverified"])
            self.assertIn("warning", unv.data)

    def test_regression_bugs_algo_dll_host_eval_persist_diagnose_and_isolation(self) -> None:
        from vision_cli.domains import algo as algo_dom
        from vision_cli.domains import comp as comp_dom
        from vision_cli.domains import diagnose as diag_dom
        from vision_cli.domains import project as proj_dom
        from vision_cli.domains import runtime as rt_dom

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin_win64"
            bin_proj = bin_dir / "Project"
            isolated_proj = root / "isolated_proj"
            com_dir = bin_dir / "Com_dll"
            ui_dir = bin_dir / "UITemplate"
            state_dir = root / "state"
            for d in (bin_proj, isolated_proj, com_dir, ui_dir, state_dir):
                d.mkdir(parents=True, exist_ok=True)
            exe = bin_dir / "MVPlatform.exe"
            exe.write_bytes(b"")
            # Bug 4: ColorStat.dll exists (without .dll in catalog library_dlls) + .ui exists
            (com_dir / "ColorStat.dll").write_bytes(b"MVP_GetDLLEntry\x00\x9d\xd3\x99\xaa\x00")
            (ui_dir / "颜色统计工具.ui").write_text(
                '<ui><widget class="QWidget"><property name="whatsThis"><string>均值范围</string></property></widget></ui>',
                encoding="utf-8",
            )
            donor_xml = (
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="WebApi服务" type="2">\r\n<创建的组件 type="1">\r\n<Val>WebApi服务-1;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="WebApi服务-1" type="2">\r\n<启动服务 type="1">\r\n<Val>true</Val>\r\n</启动服务>\r\n<服务端口号 type="1">\r\n<Val>8090</Val>\r\n</服务端口号>\r\n</Component>\r\n'
                + '<Component name="图像检测器" type="2">\r\n<创建的组件 type="1">\r\n<Val>图像检测器-3;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="图像检测器-3" type="2">\r\n<图像处理对象列表 type="1">\r\n<Val>颜色统计工具-5;</Val>\r\n</图像处理对象列表>\r\n'
                + '<选择结果显示图像工具 type="1">\r\n<Val>颜色统计工具-5</Val>\r\n</选择结果显示图像工具>\r\n'
                + '<结果图像显示工具列表 type="1">\r\n<Val>颜色统计工具-5;</Val>\r\n</结果图像显示工具列表>\r\n</Component>\r\n'
                + '<Component name="颜色统计工具" type="2">\r\n<创建的组件 type="1">\r\n<Val>颜色统计工具-5;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="颜色统计工具-5" type="2">\r\n<用户注释 type="1">\r\n<Val>x</Val>\r\n</用户注释>\r\n</Component>\r\n'
            )
            (bin_proj / "donor.xml").write_text(xs.recalc_verify_len(donor_xml), encoding="utf-8")

            cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=isolated_proj, state_dir=state_dir)

            # Static DLL + .ui evidence is not a native runtime schema: it must
            # remain unverified until a native/schema probe succeeds.
            with mock.patch("vision_cli.catalog.scan_catalog", return_value={
                "颜色统计工具": {
                    "name": "颜色统计工具",
                    "kind": "factory",
                    "description": "",
                    "projects": {"donor"},
                    "instances": {"颜色统计工具-5"},
                    "props": {"用户注释": "x"},
                    "children": set(),
                    "libs": {"ColorStat"},
                    "library_dlls": {"ColorStat"},
                    "templates": [{"project": "donor", "instance": "颜色统计工具-5", "libs": ["ColorStat"], "fallback": True}],
                    "ui_schema": {"inputs": ["均值范围"], "links": [], "outputs": ["检测结果"]},
                }
            }):
                info = algo_dom.algo_info(cfg, "颜色统计工具")
                self.assertFalse(info.data["schema_verified"])
                self.assertFalse(info.data["verified"])
                self.assertTrue(info.data["schema_static_available"])
                self.assertEqual(info.data["schema_source"], "ui_schema")

            # Bug 3: isolated project can clone components/tools from bin_dir/Project donor without failing
            with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
                proj_dom.project_new(cfg, "iso", apply=True)
                add_det = comp_dom.comp_add(cfg, "iso", "图像检测器", from_project="donor", apply=True)
                self.assertTrue(add_det.data["applied"])

            # Bug 7: remove_tool cleans 结果图像显示工具列表 & 选择结果显示图像工具 + _dangling_references catches them
            doc_clean = xs.ProjectDocument.open(bin_proj / "donor.xml")
            doc_clean.remove_tool("图像检测器-3", "颜色统计工具-5", purge=False)
            det_own = xs.own_text(xs.top_component_map(doc_clean.text)["图像检测器-3"])
            self.assertEqual(xs.get_list(det_own, "结果图像显示工具列表"), [])
            self.assertEqual(xs.get_prop(det_own, "选择结果显示图像工具"), "")
            self.assertGreaterEqual(len(xs._dangling_references(xs.recalc_verify_len(donor_xml), "颜色统计工具-5")), 3)

            # Bug 5: host_eval passes --wait and returns returncode=1 when frames_collected=0 or all snaps fail
            with (
                mock.patch("vision_cli.win_ui.start_host", return_value={"started": True, "pid": 111}),
                mock.patch("vision_cli.win_ui.stop_host", return_value={"stopped": True}),
                mock.patch("vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"),
                mock.patch("vision_cli.domains.runtime.collect_frame_samples", return_value={
                    "frames_collected": 0, "missing": ["c.x"], "summary": {"numeric": {}, "categorical": {}}, "frames": []
                }),
                mock.patch("vision_cli.domains.runtime.snap", side_effect=RuntimeError("no_img")) as snap_mock,
                mock.patch("vision_cli.win_ui.read_logs", return_value={"lines": []}),
            ):
                ev_fail = host_dom.host_eval(
                    cfg, "iso", attrs=["c.x"], frames=2, snaps=["det:out.jpg"], wait=1.25, compact=True
                )
            self.assertEqual(ev_fail.returncode, 1)
            snap_mock.assert_called_once()
            self.assertEqual(snap_mock.call_args.kwargs["wait"], 1.25)

            # Bug 6: apply_pending_persist skips dynamic ADD_*_PROP cleanly, saves static props,
            # and keeps only the uncommitted entry pending (never drops it silently).
            plan_path = rt_dom.persist_plan_path(cfg, "iso")
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            plan_path.write_text(json.dumps({
                "project": "iso",
                "pairs": {"组件管理器.用户注释": "static_ok", "管脚提取-8.保持原图灰度": "false"},
            }), encoding="utf-8")
            with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
                applied = rt_dom.apply_pending_persist(cfg, "iso")
            self.assertIsNotNone(applied)
            assert applied is not None
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["pairs"], {"组件管理器.用户注释": "static_ok"})
            self.assertIn("管脚提取-8.保持原图灰度", applied["skipped"])
            self.assertTrue(plan_path.exists())
            remaining_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(remaining_plan["pairs"], {"管脚提取-8.保持原图灰度": "false"})
            self.assertNotIn("组件管理器.用户注释", remaining_plan["pairs"])

            # Bug 2: diagnose uses vision_cli.observability (zero harness import) + get_attributes_partial
            for py_f in Path("vision_cli").rglob("*.py"):
                txt = py_f.read_text(encoding="utf-8")
                self.assertNotIn("from harness", txt, str(py_f))
                self.assertNotIn("import harness", txt, str(py_f))
            with (
                mock.patch("vision_cli.domains.host.host_status", return_value=mock.Mock(data={"running": True})),
                mock.patch("vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"),
                mock.patch("vision_cli.host_client.get_attributes_partial", return_value={
                    "values": {"组件管理器.当前工程名称": "iso"},
                    "missing": [],
                    "errors": {},
                }) as part_mock,
            ):
                dres = diag_dom.diagnose_project(cfg, "iso", live=True)
            part_mock.assert_called_once()
            self.assertEqual(dres.data["verdict"], "healthy")
            self.assertEqual(dres.data["live"]["probe_values"], {"组件管理器.当前工程名称": "iso"})

    def test_progressive_catalog_algo_compact_script_ranges_doc_l3_and_policy(self) -> None:
        from vision_cli import catalog
        from vision_cli.domains import algo as algo_dom
        from vision_cli.domains import doc as doc_dom
        from vision_cli.domains import skill as skill_dom

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _exe = _make_script_env(root)

            # Populate synthetic donor XML with camera + detector + locator + comm components
            donor_xml = (
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="虚拟相机设备" type="2">\r\n<创建的组件 type="1">\r\n<Val>虚拟相机设备-1;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="虚拟相机设备-1" type="2">\r\n<触发模式 type="1">\r\n<Val>定时</Val>\r\n</触发模式>\r\n</Component>\r\n'
                + '<Component name="模版匹配工具" type="2">\r\n<创建的组件 type="1">\r\n<Val>模版匹配工具-2;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="模版匹配工具-2" type="2">\r\n<合格分数 type="1">\r\n<Val>70</Val>\r\n</合格分数>\r\n</Component>\r\n'
                + '<Component name="串口通讯组件" type="2">\r\n<创建的组件 type="1">\r\n<Val>串口通讯组件-3;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="串口通讯组件-3" type="2">\r\n<串口号 type="1">\r\n<Val>COM1</Val>\r\n</串口号>\r\n</Component>\r\n'
            )
            (cfg.project_dir / "tpl.xml").write_text(xs.recalc_verify_len(donor_xml), encoding="utf-8")

            # 1. Unified 9-category classification & summary
            all_rows = catalog.list_types(cfg)
            summary = catalog.summarize_catalog(all_rows)
            cats = {c["category"]: c for c in summary["categories"]}
            self.assertIn("camera", cats)
            self.assertIn("locate", cats)
            self.assertIn("comm", cats)

            cam_rows = catalog.list_types(cfg, category="camera")
            self.assertEqual([r["name"] for r in cam_rows], ["虚拟相机设备"])

            # 2. Compact algo list & info drop bloat
            alist = algo_dom.algo_list(cfg, category="locate", search="模版", compact=True)
            self.assertEqual(alist.data["count"], 1)
            self.assertNotIn("template", alist.data["algorithms"][0])
            self.assertEqual(alist.data["algorithms"][0]["category"], "locate")

            ainfo_full = algo_dom.algo_info(cfg, "模版匹配工具")
            ainfo_cmp = algo_dom.algo_info(cfg, "模版匹配工具", compact=True)
            self.assertIn("sample_props", ainfo_full.data)
            self.assertNotIn("sample_props", ainfo_cmp.data)
            self.assertNotIn("templates", ainfo_cmp.data)

            # 3. script read --head / --range / conflict rejection
            multi_c = cfg.project_dir / "proj_a" / "multi.c"
            multi_c.parent.mkdir(parents=True, exist_ok=True)
            multi_c.write_text("\n".join(f"// line {i}" for i in range(1, 21)), encoding="utf-8")
            r_head = script_dom.script_read(cfg, "multi.c", project="proj_a", head=3)
            self.assertEqual(r_head.data["lines"], ["// line 1", "// line 2", "// line 3"])
            self.assertTrue(r_head.data["truncated"])
            r_rng = script_dom.script_read(cfg, "multi.c", project="proj_a", line_range="5:7")
            self.assertEqual((r_rng.data["line_start"], r_rng.data["line_end"]), (5, 7))
            self.assertEqual(r_rng.data["lines"], ["// line 5", "// line 6", "// line 7"])
            with self.assertRaises(Exception):
                script_dom.script_read(cfg, "multi.c", project="proj_a", head=2, tail=2)

            # 4. L3 doc search & show with deterministic HelpNDoc HTML cleaning + attr filter
            chm_dir = cfg.bin_dir / "AgentToolkit" / "chm_out"
            chm_dir.mkdir(parents=True, exist_ok=True)
            (chm_dir / "toc.hhc").write_text(
                '<ul><li><object type="text/sitemap">'
                '<param name="Name" value="斑点分析工具">'
                '<param name="Local" value="blob.htm">'
                '</object></li></ul>',
                encoding="gb18030",
            )
            (chm_dir / "blob.htm").write_text(
                "<html><head><style>body{}</style></head><body>"
                "<h1>斑点分析工具</h1><p>提取连通域斑点。</p>"
                "<table><tr><th>属性</th><th>说明</th></tr>"
                "<tr><td>二值化方式</td><td>手动二值化或局部自适应二值化</td></tr>"
                "<tr><td>最小面积</td><td>过滤噪点面积下限</td></tr></table>"
                "<div>Created with the Personal Edition of HelpNDoc: Free EPub</div>"
                "</body></html>",
                encoding="gb18030",
            )
            user_doc = cfg.bin_dir / "文档" / "MVP"
            user_doc.mkdir(parents=True, exist_ok=True)
            (user_doc / "C脚本说明.md").write_text("# C脚本\n\nOnImageProc ROIBuff 规则。\n", encoding="utf-8")

            srch = doc_dom.doc_search(cfg, "斑点")
            self.assertEqual(srch.data["count"], 1)
            self.assertEqual(srch.data["matches"][0]["source"], "chm")

            shown = doc_dom.doc_show(cfg, "斑点分析工具")
            self.assertNotIn("HelpNDoc", shown.data["content"])
            self.assertIn("二值化方式 | 手动二值化或局部自适应二值化", shown.data["content"])

            shown_attr = doc_dom.doc_show(cfg, "斑点分析工具", attr="最小面积")
            self.assertEqual(shown_attr.data["content"], "最小面积 | 过滤噪点面积下限")

            srch_u = doc_dom.doc_search(cfg, "ROIBuff", source="user")
            self.assertEqual(srch_u.data["matches"][0]["title"], "C脚本说明")

            # 5. New skills topics exist
            sk = skill_dom.skill_list(cfg)
            self.assertIn("c-script", sk.data["topics"])
            self.assertIn("comms-qapp", sk.data["topics"])

    def test_cam_mvs_structs_preview_configure_nic_and_comm_tcp_serial(self) -> None:
        import ctypes
        import threading
        from vision_cli import mvs_client as mvs
        from vision_cli.domains import cam as cam_dom
        from vision_cli.domains import comm as comm_dom
        from vision_cli.elevate import ElevationRequiredError
        from vision_cli.errors import RuntimeFailure

        # 1. Verify exact Hikvision MVS ctypes struct sizes match Win64 SDK headers
        self.assertEqual(ctypes.sizeof(mvs.MV_GIGE_DEVICE_INFO), 216)
        self.assertEqual(ctypes.sizeof(mvs.MV_CC_DEVICE_INFO), 636)
        self.assertEqual(ctypes.sizeof(mvs.MV_CC_DEVICE_INFO_LIST), 2056)
        self.assertEqual(ctypes.sizeof(mvs.MV_FRAME_OUT_INFO_EX), 256)
        self.assertEqual(ctypes.sizeof(mvs.MV_SAVE_IMAGE_TO_FILE_PARAM_EX), 80)
        self.assertEqual(ctypes.sizeof(mvs.MVCC_INTVALUE_EX), 96)
        self.assertEqual(ctypes.sizeof(mvs.MVCC_STRINGVALUE), 272)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _exe = _make_script_env(root)
            (cfg.bin_dir / "HikPara.xml").write_text("<Hik/>\n", encoding="utf-8")
            cam_xml = (
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="通用相机组件" type="2">\r\n<创建的组件 type="1">\r\n<Val>通用相机组件-3;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
                + '<Component name="通用相机组件-3" type="2">\r\n'
                + '<选择相机设备 type="1">\r\n<Val>虚拟相机设备</Val>\r\n</选择相机设备>\r\n'
                + '<参数描述文件 type="1">\r\n<Val></Val>\r\n</参数描述文件>\r\n'
                + '<连接相机 type="1">\r\n<Val>false</Val>\r\n</连接相机>\r\n</Component>\r\n'
            )
            (cfg.project_dir / "field_demo.xml").write_text(xs.recalc_verify_len(cam_xml), encoding="utf-8")

            # 2. NIC preview & elevation error path
            fake_nics = [{"interface": "以太网", "index": 5, "ip": "192.168.1.10", "prefix": 24, "mask": "255.255.255.0", "origin": "manual"}]
            with mock.patch("vision_cli.domains.cam.list_nics", return_value=fake_nics):
                prev_nic = cam_dom.nic_set(cfg, "以太网", "192.168.1.11", apply=False)
                self.assertFalse(prev_nic.data["applied"])
                with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="", stderr="Requested operation requires elevation.")):
                    with self.assertRaises(ElevationRequiredError):
                        cam_dom.nic_set(cfg, "以太网", "192.168.1.11", apply=True)

            # 3. Mocked cross-subnet cam_preview + cam_configure + XML bind
            class _FakeSdk:
                def __init__(self) -> None:
                    self.devices = [
                        (
                            {"id": 0},
                            {
                                "index": 0,
                                "mac": "AA:BB:CC:DD:EE:01",
                                "ip": "192.168.99.50",
                                "mask": "255.255.255.0",
                                "gateway": "0.0.0.0",
                                "host_ip": "192.168.1.10",
                                "same_subnet": False,
                                "ip_cfg": "dhcp",
                                "manufacturer": "Hikrobot",
                                "model": "MV-CA013-20GM",
                                "version": "1.0",
                                "serial": "SN001",
                                "user_name": "",
                            },
                        )
                    ]
                    self.forced_calls: list[tuple[str, bool]] = []

                def __enter__(self) -> "_FakeSdk":
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

                def enum_gige(self) -> list:
                    return list(self.devices)

                def force_ip(self, _info: object, ip: str, _mask: str, _gw: str, *, persist_static: bool) -> None:
                    self.forced_calls.append((ip, persist_static))
                    self.devices[0][1]["ip"] = ip
                    self.devices[0][1]["same_subnet"] = True
                    if persist_static:
                        self.devices[0][1]["ip_cfg"] = "static"

                def set_user_name(self, _info: object, name: str) -> str:
                    self.devices[0][1]["user_name"] = name
                    return name

                def capture_preview(self, _info: object, out_path: Path, *, timeout_ms: int = 2000) -> dict:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(b"\xff\xd8\xff\xd9")
                    return {"path": str(out_path), "width": 640, "height": 480, "frame_num": 1, "bytes": 4}

            fake_sdk = _FakeSdk()
            with mock.patch("vision_cli.mvs_client.MvsSdk", return_value=fake_sdk):
                pv = cam_dom.cam_preview(cfg, out_dir=str(root / "pv"))
                self.assertEqual(pv.returncode, 0)
                self.assertEqual(pv.data["ok_count"], 1)
                self.assertTrue(pv.data["previews"][0]["temp_ip_applied"].startswith("192.168.1."))
                self.assertEqual(fake_sdk.forced_calls[0][1], False)  # temporary IP only

                prev_cfg = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.21", name="CamTop",
                    bind_project="field_demo", comp="通用相机组件-3", apply=False
                )
                self.assertFalse(prev_cfg.data["applied"])

                app_cfg = cam_dom.cam_configure(
                    cfg, serial="SN001", ip="192.168.1.21", name="CamTop",
                    bind_project="field_demo", comp="通用相机组件-3", apply=True
                )
                self.assertTrue(app_cfg.data["applied"])
                self.assertEqual(app_cfg.data["camera_after"]["ip"], "192.168.1.21")
                self.assertEqual(app_cfg.data["camera_after"]["ip_cfg"], "static")
                self.assertEqual(app_cfg.data["readback_name"], "CamTop")
                saved_xml = xs.read_text(cfg.project_dir / "field_demo.xml")
                blk_own = xs.own_text(xs.top_component_map(saved_xml)["通用相机组件-3"])
                self.assertEqual(xs.get_prop(blk_own, "选择相机设备"), "CamTop")
                self.assertEqual(xs.get_prop(blk_own, "连接相机"), "true")
                self.assertEqual(xs.get_prop(blk_own, "参数描述文件"), "HikPara.xml")

            # 4. Real TCP loopback (tcp_listen + tcp_test) & serial validation
            import socket
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe_sock.bind(("127.0.0.1", 0))
            port = probe_sock.getsockname()[1]
            probe_sock.close()

            srv_holder: list = []
            t = threading.Thread(
                target=lambda: srv_holder.append(
                    comm_dom.tcp_listen(cfg, port, host="127.0.0.1", timeout=5.0, reply="4F 4B", as_hex=True, count=1)
                ),
                daemon=True,
            )
            t.start()
            import time as _time
            _time.sleep(0.15)
            cli_res = comm_dom.tcp_test(cfg, "127.0.0.1", port, send="50 49 4E 47", as_hex=True, expect="4F 4B")
            t.join(timeout=5.0)
            self.assertEqual(cli_res.returncode, 0)
            self.assertTrue(cli_res.data["expect_matched"])
            self.assertEqual(srv_holder[0].returncode, 0)
            self.assertEqual(srv_holder[0].data["connections"][0]["received"]["text"], "PING")

            with self.assertRaises(RuntimeFailure):
                comm_dom.serial_test(cfg, "COM254", timeout=0.2)

    def test_mvs_sdk_tolerates_old_runtime_without_global_initialize(self) -> None:
        from vision_cli import mvs_client as mvs

        class _OldRuntimeDll:
            def __getattr__(self, name: str):
                if name in {"MV_CC_Initialize", "MV_CC_Finalize", "MV_CC_SaveImageToFileEx"}:
                    raise AttributeError(name)
                return mock.Mock()

        with tempfile.TemporaryDirectory() as tmp:
            dll_path = Path(tmp) / "MvCameraControl.dll"
            dll_path.write_bytes(b"MZ")
            with mock.patch("vision_cli.mvs_client.ctypes.WinDLL", return_value=_OldRuntimeDll()):
                sdk = mvs.MvsSdk(dll_path=dll_path)
                self.assertIsNone(sdk._init_fn)
                self.assertIsNone(sdk._finalize_fn)
                self.assertIsNone(sdk._save_image_ex_fn)
                with sdk:
                    self.assertTrue(sdk._initialized)
                self.assertFalse(sdk._initialized)

    def test_cli_fixes_persist_validate_logs_doc_chm_compact_ui_schema_and_route(self) -> None:
        from datetime import datetime
        from vision_cli import catalog, cli, win_ui
        from vision_cli.domains import (
            diagnose as diag_dom,
            doc as doc_dom,
            host as host_dom,
            route as route_dom,
            runtime as rt_dom,
            skill as skill_dom,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _exe = _make_script_env(root)
            cfg.log_dir.mkdir(parents=True, exist_ok=True)
            (cfg.com_dll_dir / "PowerCV.dll").write_bytes(b"MVP_GetDLLEntry")
            (cfg.com_dll_dir / "BasePackage.dll").write_bytes(b"MVP_GetDLLEntry")

            # 1. Dynamic C-script persist plan skips ValidationError & unlinks persist_plan JSON
            proj_file = cfg.project_dir / "dyn_proj.xml"
            raw_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="虚拟相机设备" type="1"><创建的组件 type="1"><Val>虚拟相机设备-1;</Val></创建的组件></Component>\r\n'
                + '<Component name="虚拟相机设备-1" type="2">'
                + '<区域位置 type="1"><Val>(20,100),(120,200)</Val></区域位置>'
                + '<Component name="图像发送槽" type="2"><接收槽位列表 type="1"><Val></Val></接收槽位列表></Component></Component>\r\n'
                + '<Component name="图像检测器" type="1"><创建的组件 type="1"><Val>图像检测器-2;</Val></创建的组件></Component>\r\n'
                + '<Component name="图像检测器-2" type="2">'
                + '<区域位置 type="1"><Val>(260,100),(360,220)</Val></区域位置>'
                + '<图像处理对象列表 type="1"><Val>斑点分析工具-3;</Val></图像处理对象列表>'
                + '<结果图像显示工具列表 type="1"><Val>斑点分析工具-3;</Val></结果图像显示工具列表>'
                + '<选择结果显示图像工具 type="1"><Val>斑点分析工具-3</Val></选择结果显示图像工具>'
                + '<Component name="图像接收槽" type="2"></Component></Component>\r\n'
                + '<Component name="斑点分析工具" type="1"><创建的组件 type="1"><Val>斑点分析工具-3;</Val></创建的组件></Component>\r\n'
                + '<Component name="斑点分析工具-3" type="2"><区域位置 type="1"><Val>(1,1),(10,10)</Val></区域位置></Component>\r\n'
                + '<Component name="槽位连接线" type="1"><创建的组件 type="1"><Val></Val></创建的组件></Component>\r\n'
            )
            proj_file.write_text(raw_xml, encoding="utf-8")
            rt_dom.queue_persist_writes(
                cfg,
                "dyn_proj",
                [{"attribute": "C语言脚本对象-8.二值化阈值", "readback": "165"}],
            )
            plan_path = rt_dom.persist_plan_path(cfg, "dyn_proj")
            self.assertTrue(plan_path.is_file())
            with mock.patch("vision_cli.win_ui.stop_host", return_value={"stopped": True}):
                hstop = host_dom.host_stop(cfg, project="dyn_proj", save=False)
            self.assertNotIn("persist_error", hstop.data)
            self.assertTrue(plan_path.exists())
            self.assertIn("C语言脚本对象-8.二值化阈值", hstop.data["persisted_plan"]["skipped"])
            remaining_plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(remaining_plan["pairs"], {"C语言脚本对象-8.二值化阈值": "165"})

            # 2. Strict validation catches dangling 结果图像显示工具列表 / 选择结果显示图像工具
            bad_xml = raw_xml.replace(
                "<选择结果显示图像工具 type=\"1\"><Val>斑点分析工具-3</Val></选择结果显示图像工具>",
                "<选择结果显示图像工具 type=\"1\"><Val>斑点分析工具-99</Val></选择结果显示图像工具>",
            ).replace(
                "<结果图像显示工具列表 type=\"1\"><Val>斑点分析工具-3;</Val></结果图像显示工具列表>",
                "<结果图像显示工具列表 type=\"1\"><Val>斑点分析工具-99;</Val></结果图像显示工具列表>",
            )
            bad_rep = xs.validate_text(xs.recalc_verify_len(bad_xml), strict=True)
            self.assertFalse(bad_rep.ok)
            self.assertTrue(any("结果图像显示工具列表" in e for e in bad_rep.errors))
            self.assertTrue(any("选择结果显示图像工具" in e for e in bad_rep.errors))

            # 3. Auto-orthogonal route set --line without --points
            r_auto = route_dom.route_set(
                cfg, "dyn_proj", "虚拟相机设备-1:图像发送槽", ["图像检测器-2:图像接收槽"], line=True, apply=True
            )
            self.assertEqual(len(r_auto.data["lines"]), 1)
            self.assertTrue(xs.validate_text(xs.read_text(proj_file), strict=True).ok)

            # 4. Log filtering: exclude TCC MVP_Printf, teardown noise & stale sessions
            today = datetime.now().strftime("%Y%m%d")
            (cfg.log_dir / f"{today}.log").write_bytes(
                (
                    "\n\n"
                    "! 00-01-00-001   旧会话错误: 不能找到组件\n"
                    "* 00-10-00-001   成功加载动态链接库文件:PowerCV.dll\n"
                    "* 00-10-00-050   WebApi服务-1:OnStartWorking called\n"
                    "! 00-10-01-100   TCC: pin_extract ok frames=24\n"
                    "! 00-10-01-200   WebApi_GetAttrVal:不能找到属性\n"
                    "! 00-10-02-200   有客户端退出!当前客户数:0\n"
                    "! 00-10-02-210   socket_accept返回错误!\n"
                    "! 00-10-03-001   真实告警: 超时\n"
                    "! 00-10-05-999   真实告警: 超时\n"
                ).encode("gbk")
            )
            noisy = win_ui.read_logs(cfg, errors_only=True, since_last_session=True, exclude_noise=True)
            self.assertEqual(len(noisy["lines"]), 3)  # WebApi_GetAttrVal + 2x 真实告警
            self.assertEqual(noisy["filtered_noise_count"], 3)
            hl_cmp = host_dom.host_logs(cfg, tail=10, errors_only=True, compact=True, since_last_session=True)
            self.assertTrue(all(ln.strip() for ln in hl_cmp.data["lines"]))
            self.assertFalse(any("TCC:" in ln for ln in hl_cmp.data["lines"]))
            self.assertTrue(any("00-10-05-999" in ln and "(x2)" in ln for ln in hl_cmp.data["lines"]))
            # diagnose ignores WebApi_GetAttrVal probe misses & maps factory type cleanly
            proj_custom = cfg.project_dir / "custom_script_proj.xml"
            proj_custom_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="图像检测器" type="1"><创建的组件 type="1"><Val>图像检测器-2;</Val></创建的组件></Component>\r\n'
                + '<Component name="图像检测器-2" type="2">'
                + '<区域位置 type="1"><Val>(200,100),(300,220)</Val></区域位置>'
                + '<图像处理对象列表 type="1"><Val>管脚提取脚本-5;</Val></图像处理对象列表>'
                + '<Component name="图像接收槽" type="2"><图像宽度 type="1"><Val>648</Val></图像宽度><图像高度 type="1"><Val>492</Val></图像高度></Component>'
                + '</Component>\r\n'
                + '<Component name="C语言脚本对象" type="1"><创建的组件 type="1"><Val>管脚提取脚本-5;</Val></创建的组件></Component>\r\n'
                + '<Component name="管脚提取脚本-5" type="2"><区域位置 type="1"><Val>(0,0),(648,492)</Val></区域位置></Component>\r\n'
            )
            proj_custom.write_bytes(proj_custom_xml.encode("utf-8"))
            with mock.patch("vision_cli.win_ui.read_logs", return_value={"lines": ["! 00-10-01-200   WebApi_GetAttrVal:不能找到属性"]}):
                diag_res = diag_dom.diagnose_project(cfg, "custom_script_proj")
            self.assertEqual(diag_res.data["verdict"], "healthy")
            self.assertEqual(diag_res.data["monitor_profile"]["stage_probes"]["process"][0]["tools"][0]["type"], "C语言脚本对象")

            # 5. CHM container doc aggregation + line-based --head/--tail + char-based --offset/--max-chars
            chm_dir = cfg.bin_dir / "AgentToolkit" / "chm_out"
            chm_dir.mkdir(parents=True, exist_ok=True)
            (chm_dir / "toc.hhc").write_text(
                '<ul><li><object type="text/sitemap">'
                '<param name="Name" value="斑点分析工具">'
                '<param name="Local" value="parent.htm"></object>'
                '<ul><li><object type="text/sitemap">'
                '<param name="Name" value="输入属性">'
                '<param name="Local" value="child1.htm"></object></li></ul></li></ul>',
                encoding="gb18030",
            )
            (chm_dir / "parent.htm").write_text("<html><body><p>斑点分析工具</p><p>目录</p></body></html>", encoding="gb18030")
            (chm_dir / "child1.htm").write_text(
                "<html><body><p>二值化下限值 说明 " + ("X" * 120) + "</p></body></html>", encoding="gb18030"
            )
            p1 = doc_dom.doc_show(cfg, "斑点分析工具", max_chars=40)
            self.assertTrue(p1.data["has_more"])
            self.assertEqual(p1.data["next_offset"], 40)
            p2 = doc_dom.doc_show(cfg, "斑点分析工具", offset=p1.data["next_offset"], full=True)
            self.assertFalse(p2.data["has_more"])
            self.assertIn("二值化下限值", p1.data["content"] + p2.data["content"])
            p_head = doc_dom.doc_show(cfg, "斑点分析工具", head=1)
            self.assertLess(len(p_head.data["content"].splitlines()), 2)

            # 6. script read strips NUL, script list --compact, unbound script_test --project fallback
            c_nul = cfg.project_dir / "dyn_proj" / "nul_test.c"
            c_nul.parent.mkdir(parents=True, exist_ok=True)
            c_nul.write_bytes(b"int main(){return 1;}\n\x00\x00")
            sr = script_dom.script_read(cfg, "nul_test.c", project="dyn_proj")
            self.assertEqual(sr.data["lines"], ["int main(){return 1;}"])
            sl_cmp = script_dom.script_list(cfg, compact=True)
            self.assertNotIn("project_scripts", sl_cmp.data)
            self.assertNotIn("com_dll_scripts", sl_cmp.data)
            self.assertEqual(sl_cmp.data["count"], 1)
            c_unbound = cfg.project_dir / "custom_script_proj" / "unbound.c"
            c_unbound.parent.mkdir(parents=True, exist_ok=True)
            c_unbound.write_bytes(b"int main(){return 1;}\n")
            proc_ok = SimpleNamespace(returncode=0, stdout=b"[Step 1] Compilation OK\n[Step 2] Relocation OK\n", stderr=b"")
            with mock.patch("subprocess.run", return_value=proc_ok):
                st_unbound = script_dom.script_test(cfg, "unbound.c", project="custom_script_proj", compact=True)
            self.assertEqual(st_unbound.returncode, 0)
            self.assertEqual(st_unbound.data["owner_component"], "管脚提取脚本-5")

            # 6b. tool add C语言脚本对象 resets donor ROI/paths; route set --line auto-fetches 槽位连接线 factory
            donor_c = cfg.project_dir / "donor_c.xml"
            donor_c_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="C语言脚本对象" type="1"><创建的组件 type="1"><Val>C语言脚本对象-4;</Val></创建的组件></Component>\r\n'
                + '<Component name="C语言脚本对象-4" type="2">'
                + '<区域位置 type="1"><Val>(111,88),(423,153)</Val></区域位置>'
                + '<输出图像 type="1"><Val>用户自绘图形</Val></输出图像>'
                + '<组件源代码文件 type="6"><Val>C语言脚本对象-4.c</Val></组件源代码文件>'
                + '<保存路径 type="1"><Val>d:/draw_test.bmp</Val></保存路径>'
                + '</Component>\r\n'
                + '<Component name="槽位连接线" type="1"><创建的组件 type="1"><Val></Val></创建的组件></Component>\r\n'
            )
            donor_c.write_text(donor_c_xml, encoding="utf-8")
            doc_san = xs.ProjectDocument.open(proj_custom)
            added_c = doc_san.add_tool("图像检测器-2", "C语言脚本对象", from_text=donor_c_xml)
            added_own = xs.own_text(xs.top_component_map(doc_san.text)[added_c])
            self.assertEqual(xs.get_prop(added_own, "区域位置"), "(0,0),(648,492)")
            self.assertEqual(xs.get_prop(added_own, "组件源代码文件"), "")
            self.assertEqual(xs.get_prop(added_own, "输出图像"), "图像处理结果")
            self.assertEqual(xs.get_prop(added_own, "保存路径"), "")

            # route set --line auto-imports 槽位连接线 factory without explicit --from-project
            no_line_proj = cfg.project_dir / "noline.xml"
            no_line_proj.write_text(xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="虚拟相机设备-1" type="2"><区域位置 type="1"><Val>(20,100),(120,200)</Val></区域位置>'
                + '<Component name="图像发送槽" type="2"><接收槽位列表 type="1"><Val></Val></接收槽位列表></Component></Component>\r\n'
                + '<Component name="图像检测器-2" type="2"><区域位置 type="1"><Val>(260,100),(360,220)</Val></区域位置>'
                + '<Component name="图像接收槽" type="2"></Component></Component>\r\n'
            ), encoding="utf-8")
            r_no_fp = route_dom.route_set(
                cfg, "noline", "虚拟相机设备-1:图像发送槽", ["图像检测器-2:图像接收槽"], line=True, apply=True
            )
            self.assertEqual(len(r_no_fp.data["lines"]), 1)

            # host eval --wait >0 without --sync-comp auto-discovers counter or falls back on no_sync_counter
            from vision_cli.errors import ValidationError as _ValErr
            fb_calls: list[float] = []

            def _fake_snap(*_a, **kw):
                fb_calls.append(kw["wait"])
                if kw["wait"] > 0:
                    raise _ValErr("no sync", details={"failure": {"reason": "no_sync_counter"}})
                return mock.Mock(data={"fresh": None, "image": {"path": "x.jpg"}})

            with (
                mock.patch("vision_cli.win_ui.start_host", return_value={"pid": 1}),
                mock.patch("vision_cli.win_ui.stop_host", return_value={"stopped": True}),
                mock.patch("vision_cli.win_ui.read_logs", return_value={"lines": []}),
                mock.patch("vision_cli.host_client.discover_base", return_value="http://127.0.0.1:8090/mvp/"),
                mock.patch("vision_cli.host_client.get_components", return_value=["图像检测器-3"]),
                mock.patch("vision_cli.domains.runtime.collect_frame_samples", return_value={"frames_collected": 2, "summary": {"numeric": {}, "categorical": {}}, "missing": [], "frames": []}),
                mock.patch("vision_cli.domains.runtime.snap", side_effect=_fake_snap),
            ):
                ev_fb = host_dom.host_eval(cfg, "noline", attrs=["图像检测器-3.是否合格"], frames=2, snaps=["图像检测器-3:x.jpg"], wait=1.5)
            self.assertEqual(ev_fb.returncode, 0)
            self.assertEqual(fb_calls, [1.5, 0.0])
            self.assertEqual(ev_fb.data["snaps"][0]["sync_fallback"], "no_sync_counter_found_used_wait_0")

            # 7. skill context --compact shrinks output; ui_schema keeps picker inputs; template rank avoids board_pins
            sk_cmp = skill_dom.skill_context(cfg, project="dyn_proj", compact=True)
            self.assertTrue(sk_cmp.data["compact"])
            self.assertIn("ready_algorithms_by_category", sk_cmp.data)
            self.assertNotIn("library_algorithms", sk_cmp.data)

            ui_file = cfg.bin_dir / "UITemplate" / "template_ui" / "测试工具.ui"
            ui_file.parent.mkdir(parents=True, exist_ok=True)
            ui_file.write_text(
                '<ui version="4.0"><widget class="QWidget">'
                '<widget class="QLineEdit" name="e1"><property name="readOnly"><bool>true</bool></property>'
                '<property name="whatsThis"><string>图像源</string></property></widget>'
                '<widget class="QLineEdit" name="e2"><property name="readOnly"><bool>true</bool></property>'
                '<property name="whatsThis"><string>组件源代码文件</string></property></widget>'
                '<widget class="QComboBox" name="cb1"><property name="whatsThis"><string>空枚举框</string></property></widget>'
                '<widget class="QLineEdit" name="o1"><property name="readOnly"><bool>false</bool></property>'
                '<property name="whatsThis"><string>当前斑点个数</string></property></widget>'
                '</widget></ui>',
                encoding="utf-8",
            )
            parsed_ui = catalog._extract_ui_schema(ui_file)
            assert parsed_ui is not None
            self.assertIn("图像源", parsed_ui["inputs"])
            self.assertIn("组件源代码文件", parsed_ui["inputs"])
            self.assertIn("当前斑点个数", parsed_ui["outputs"])
            self.assertNotIn("空枚举框", parsed_ui["enums"])

            ranked = catalog._sort_templates([
                {"project": "board_pins_cli", "instance": "斑点分析工具-1", "libs": [], "fallback": False},
                {"project": "MVPProject-1", "instance": "斑点分析工具-2", "libs": [], "fallback": False},
            ])
            self.assertEqual(ranked[0]["project"], "MVPProject-1")

            # 8. CLI tool del purges orphan node by default; --keep-component retains it
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main([
                    "tool", "del", "dyn_proj", "图像检测器-2", "斑点分析工具-3", "--apply", "--json",
                    "--bin-dir", str(cfg.bin_dir), "--project-dir", str(cfg.project_dir), "--state-dir", str(cfg.state_dir),
                ])
            self.assertEqual(rc, 0)
            self.assertNotIn("斑点分析工具-3", xs.top_component_map(xs.read_text(proj_file)))


if __name__ == "__main__":
    unittest.main()
