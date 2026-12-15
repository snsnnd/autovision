"""Unit and integration tests for C+.ui twin generator and golden sample target regression."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path

from unittest import mock

from vision_cli import daemon as daemon_mod
from vision_cli.buffer_store import RingBufferStore
from vision_cli.cli import main as cli_main
from vision_cli.config import RuntimeConfig
from vision_cli.domains import buffer as buf_dom
from vision_cli.domains import doctor as doctor_dom
from vision_cli.domains import flow as flow_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import script as script_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import ConflictError, ValidationError
from vision_cli.script_ui import extract_ui_whatsthis

REAL_MVPSCRIPTTEST = Path(r"D:\vision_work\bin_win64\MVPScriptTest.exe")
REAL_MAIN_UI = Path(r"D:\vision_work\bin_win64\Project\class\ui\f_mainFrame.ui")


def _write_minimal_main_ui(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>f_mainFrame</class>
 <widget class="QMainWindow" name="f_mainFrame">
  <widget class="QWidget" name="f_ImgObjToolBar">
   <layout class="QGridLayout" name="auto_tool_layout">
    <item row="0" column="0">
     <widget class="QPushButton" name="auto_tool_existing">
      <property name="checkable"><bool>true</bool></property>
      <property name="whatsThis"><string>C语言脚本对象</string></property>
      <property name="text"><string>C语言脚本对象</string></property>
     </widget>
    </item>
   </layout>
  </widget>
 </widget>
</ui>
""",
        encoding="utf-8",
    )


class ScriptUiAndBaselineTests(unittest.TestCase):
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

        self.project_name = "U203Demo"
        self.project_xml = self.proj_dir / f"{self.project_name}.xml"
        self.project_xml.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<MVPProject />\n', encoding="utf-8")
        (self.proj_dir / self.project_name).mkdir(parents=True, exist_ok=True)

        # Copy MVPScriptTest.exe + tcc runtime only if available? Or symlink/use real bin_dir ONLY as cfg.bin_dir?
        # Never write to D:\vision_work\bin_win64: keep cfg.project_dir isolated unless compiling via real MVPScriptTest.
        _write_minimal_main_ui(self.proj_dir / "class" / "ui" / "f_mainFrame.ui")

        self.cfg = RuntimeConfig.load(
            bin_dir=self.bin_dir,
            project_dir=self.proj_dir,
            state_dir=self.state_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_direct_ui_write_backs_up_and_checks_holders(self) -> None:
        params = json.dumps([{"name": "阈值", "type": "int", "default": 100}], ensure_ascii=False)
        target_ui_dir = self.proj_dir / "class" / "ui"
        target_main_ui = target_ui_dir / "f_mainFrame.ui"

        # Preview first: does not modify existing f_mainFrame.ui
        prev = script_dom.script_ui_bind(
            self.cfg,
            self.project_name,
            "直接插件",
            params_json=params,
            main_ui=str(target_main_ui),
            apply=False,
        )
        self.assertFalse(prev.data["main_ui_bind"]["applied"])
        self.assertFalse((target_ui_dir / "直接插件.ui").exists())

        # Holder check blocks live UI overwrite inside bin_dir
        with mock.patch("vision_cli.xml_store.assert_no_holders", side_effect=ConflictError("holder running")):
            with self.assertRaises(ConflictError):
                script_dom.script_ui_bind(
                    self.cfg,
                    self.project_name,
                    "直接插件",
                    params_json=params,
                    main_ui=str(target_main_ui),
                    apply=True,
                )

        # Clean apply writes directly with backup into state_dir/ui_backups
        with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
            applied = script_dom.script_ui_bind(
                self.cfg,
                self.project_name,
                "直接插件",
                params_json=params,
                main_ui=str(target_main_ui),
                apply=True,
            )
        self.assertTrue(applied.data["main_ui_bind"]["applied"])
        self.assertTrue(Path(applied.data["main_ui_bind"]["backup_path"]).is_file())
        self.assertTrue((target_ui_dir / "直接插件.ui").is_file())

    def test_declarative_c_ui_twin_and_main_ui_idempotent_bind(self) -> None:
        params_list = [
            {"name": "二值阈值", "type": "int", "default": 128, "min": 0, "max": 255, "group": "算法参数"},
            {"name": "最小面积", "type": "float", "default": 24.5, "min": 1.0, "max": 9999.0, "group": "算法参数"},
            {"name": "启用滤波", "type": "bool", "default": True, "group": "算法参数"},
            {"name": "检测模式", "type": "enum", "choices": ["标准", "高精度"], "default": "高精度", "group": "算法参数"},
            {"name": "检出点数", "type": "int", "default": 0, "group": "输出结果", "output": True, "readonly": True},
        ]
        params_json = json.dumps(params_list, ensure_ascii=False)

        # If real MVPScriptTest.exe exists, copy/compile in isolated tmp cfg so verify=True exercises real TCC compiler!
        if REAL_MVPSCRIPTTEST.is_file():
            compile_cfg = RuntimeConfig.load(
                bin_dir=REAL_MVPSCRIPTTEST.parent,
                project_dir=self.proj_dir,
                state_dir=self.state_dir,
            )
        else:
            # No real compiler in unit sandbox -> test render+write via no_verify / ui_bind
            compile_cfg = self.cfg

        ui_out_dir = self.root / "staged_ui"
        main_ui_path = ui_out_dir / "f_mainFrame.ui"

        if REAL_MVPSCRIPTTEST.is_file():
            # 1) Preview first (neither .c nor .ui nor f_mainFrame.ui should exist on disk)
            prev = script_dom.script_scaffold(
                compile_cfg,
                self.project_name,
                "u203_pad.c",
                mode="image",
                params_json=params_json,
                with_ui=True,
                factory="U203焊盘工具",
                ui_dir=str(ui_out_dir),
                main_ui=str(main_ui_path),
                bootstrap_ui=True,
                apply=False,
            )
            self.assertEqual(prev.returncode, 0, prev.text)
            self.assertFalse((self.proj_dir / self.project_name / "u203_pad.c").exists())
            self.assertFalse((ui_out_dir / "U203焊盘工具.ui").exists())
            self.assertFalse(main_ui_path.exists())

            # 2) Apply creates compiled GBK .c + .ui + bound f_mainFrame.ui
            res = script_dom.script_scaffold(
                compile_cfg,
                self.project_name,
                "u203_pad.c",
                mode="image",
                params_json=params_json,
                with_ui=True,
                factory="U203焊盘工具",
                ui_dir=str(ui_out_dir),
                main_ui=str(main_ui_path),
                bootstrap_ui=True,
                apply=True,
            )
            self.assertEqual(res.returncode, 0, res.text)
            self.assertTrue(res.data["compile_check"]["compile_ok"])
            self.assertTrue((self.proj_dir / self.project_name / "u203_pad.c").is_file())
        else:
            res = script_dom.script_ui_bind(
                compile_cfg,
                self.project_name,
                "U203焊盘工具",
                params_json=params_json,
                ui_dir=str(ui_out_dir),
                main_ui=str(main_ui_path),
                bootstrap_ui=True,
                apply=True,
            )
            self.assertEqual(res.returncode, 0, res.text)

        ui_file = ui_out_dir / "U203焊盘工具.ui"
        self.assertTrue(ui_file.is_file())
        ui_xml = ui_file.read_text(encoding="utf-8")
        whatsthis = extract_ui_whatsthis(ui_xml)
        self.assertEqual(whatsthis, [p["name"] for p in params_list])

        root_ui = ET.fromstring(ui_xml)
        classes = {
            w.findtext("./property[@name='whatsThis']/string"): w.attrib.get("class")
            for w in root_ui.findall(".//widget")
            if w.findtext("./property[@name='whatsThis']/string")
        }
        self.assertEqual(classes["二值阈值"], "QSpinBox")
        self.assertEqual(classes["最小面积"], "QDoubleSpinBox")
        self.assertEqual(classes["启用滤波"], "QCheckBox")
        self.assertEqual(classes["检测模式"], "QComboBox")
        self.assertEqual(classes["检出点数"], "QLineEdit")

        # Verify f_mainFrame.ui button inserted at row=1
        main_root = ET.fromstring(main_ui_path.read_text(encoding="utf-8"))
        btns = [
            btn.findtext("./property[@name='whatsThis']/string")
            for btn in main_root.findall(".//widget[@name='f_ImgObjToolBar']//widget[@class='QPushButton']")
        ]
        self.assertEqual(btns, ["C语言脚本对象", "U203焊盘工具"])

        # Re-bind idempotency check
        again = script_dom.script_ui_bind(
            compile_cfg,
            self.project_name,
            "U203焊盘工具",
            ui_file=str(ui_file),
            main_ui=str(main_ui_path),
            apply=True,
        )
        self.assertTrue(again.data["main_ui_bind"]["already_bound"])

        # Check script_ui_bind from existing .c script detects mismatch against partial .ui
        if REAL_MVPSCRIPTTEST.is_file():
            partial_ui = self.root / "partial.ui"
            partial_ui.write_text('<ui version="4.0"><widget class="QWidget" name="p"><widget class="QLineEdit" name="x"><property name="whatsThis"><string>二值阈值</string></property></widget></widget></ui>', encoding="utf-8")
            chk = script_dom.script_ui_bind(
                compile_cfg,
                self.project_name,
                "U203焊盘工具",
                script="u203_pad.c",
                ui_file=str(partial_ui),
            )
            self.assertEqual(chk.returncode, 1)
            self.assertFalse(chk.data["ui_check"]["ok"])
            self.assertIn("最小面积", chk.data["ui_check"]["missing_in_ui"])

    def test_golden_baseline_with_targets_and_regression_detection(self) -> None:
        # Prepare two pinned sample images in RingBufferStore
        img_ok = self.root / "sample_ok.png"
        img_ng = self.root / "sample_ng.png"
        img_ok.write_bytes(b"\x89PNG\r\n\x1a\nOKIMG")
        img_ng.write_bytes(b"\x89PNG\r\n\x1a\nNGIMG")

        rec_ok = buf_dom.buffer_ingest(
            self.cfg,
            self.project_name,
            image=str(img_ok),
            status="ok",
            pinned=True,
            metrics_json=json.dumps({"score": 98.0, "缺陷数": 0, "判定结果": "合格"}, ensure_ascii=False),
            note="良品黄金图",
        ).data
        rec_ng = buf_dom.buffer_ingest(
            self.cfg,
            self.project_name,
            image=str(img_ng),
            status="ng",
            pinned=True,
            metrics_json=json.dumps({"score": 42.0, "缺陷数": 3, "判定结果": "不合格"}, ensure_ascii=False),
            note="必检连锡NG",
        ).data
        cid_ok = rec_ok["record"]["capture_id"]
        cid_ng = rec_ng["record"]["capture_id"]

        targets = {
            cid_ok: {
                "score": {"target": 100.0, "tol": 5.0},
                "缺陷数": {"max": 0},
                "判定结果": {"eq": "合格"},
            },
            cid_ng: {
                "缺陷数": {"min": 2, "target": 3, "tol": 1},
                "判定结果": {"eq": "不合格"},
            },
        }
        # Preview baseline-set first
        prev = buf_dom.buffer_baseline_set(
            self.cfg,
            self.project_name,
            from_buffer_pinned=True,
            targets_json=json.dumps(targets, ensure_ascii=False),
            apply=False,
        )
        self.assertFalse(prev.data["applied"])
        self.assertEqual(prev.data["case_count"], 2)

        # Apply baseline-set
        saved = buf_dom.buffer_baseline_set(
            self.cfg,
            self.project_name,
            from_buffer_pinned=True,
            targets_json=json.dumps(targets, ensure_ascii=False),
            apply=True,
        )
        self.assertTrue(saved.data["applied"])
        self.assertEqual(saved.data["target_rule_count"], 5)

        shown = buf_dom.buffer_baseline_show(self.cfg, self.project_name)
        self.assertEqual(len(shown.data["cases"]), 2)

        # Run 1: Pass cleanly and get closer to score=100 (99.0 vs baseline 98.0)
        obs_pass = {
            cid_ok: {"status": "ok", "metrics": {"score": 99.0, "缺陷数": 0, "判定结果": "合格"}},
            cid_ng: {"status": "ng", "metrics": {"score": 40.0, "缺陷数": 3, "判定结果": "不合格"}},
        }
        obs_file = self.root / "obs_pass.json"
        obs_file.write_text(json.dumps(obs_pass, ensure_ascii=False), encoding="utf-8")

        run_ok = buf_dom.buffer_baseline_run(
            self.cfg,
            self.project_name,
            metrics_file=str(obs_file),
            save_history=True,
            apply=True,
        )
        self.assertEqual(run_ok.returncode, 0, run_ok.text)
        self.assertEqual(run_ok.data["passed_count"], 2)
        self.assertEqual(run_ok.data["regressed_count"], 0)
        ok_res = next(r for r in run_ok.data["results"] if r["case_id"] == cid_ok)
        score_chk = next(t for t in ok_res["target_checks"] if t["metric"] == "score")
        self.assertEqual(score_chk["delta_from_target"], -1.0)
        self.assertEqual(score_chk["drift_vs_baseline"], "closer_to_target")

        # Run 2: Regression! cid_ok drops to 88.0 (> tol 5) and flips ok -> ng; cid_ng misses defect!
        obs_fail = {
            cid_ok: {"status": "ng", "metrics": {"score": 88.0, "缺陷数": 1, "判定结果": "不合格"}},
            cid_ng: {"status": "ok", "metrics": {"score": 90.0, "缺陷数": 0, "判定结果": "合格"}},
        }
        run_bad = buf_dom.buffer_baseline_run(
            self.cfg,
            self.project_name,
            metrics_file=json.dumps(obs_fail, ensure_ascii=False),
            apply=False,
        )
        self.assertEqual(run_bad.returncode, 1, run_bad.data)
        self.assertEqual(run_bad.data["failed_count"], 2)
        self.assertEqual(set(run_bad.data["regressed_cases"]), {cid_ok, cid_ng})

        # Delete preview & apply
        del_prev = buf_dom.buffer_baseline_del(self.cfg, self.project_name, apply=False)
        self.assertFalse(del_prev.data["deleted"])
        del_ok = buf_dom.buffer_baseline_del(self.cfg, self.project_name, apply=True)
        self.assertTrue(del_ok.data["deleted"])

    def test_cli_entry_min_json_baseline_and_ui_bind(self) -> None:
        img = self.root / "cli_sample.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nCLI")
        spec_json = json.dumps(
            {
                "targets": {"area": {"target": 500, "tol": 20}},
                "cases": [{"case_id": "g1", "image_path": str(img), "expect": {"status": "ok"}}],
            },
            ensure_ascii=False,
        )
        buf_out = io.StringIO()
        with redirect_stdout(buf_out):
            rc = cli_main(
                [
                    "--local",
                    "--min-json",
                    "--bin-dir",
                    str(self.bin_dir),
                    "--project-dir",
                    str(self.proj_dir),
                    "--state-dir",
                    str(self.state_dir),
                    "buffer",
                    "baseline-set",
                    self.project_name,
                    "--spec",
                    spec_json,
                    "--apply",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf_out.getvalue().strip())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["case_count"], 1)

    def test_baseline_run_with_real_mvpscripttest_script(self) -> None:
        if not REAL_MVPSCRIPTTEST.is_file():
            self.skipTest("MVPScriptTest.exe 不可用")
        compile_cfg = RuntimeConfig.load(
            bin_dir=REAL_MVPSCRIPTTEST.parent,
            project_dir=self.proj_dir,
            state_dir=self.state_dir,
        )
        script_src = """// test golden offline runner
#include "mvp.h"
void main(MVP_HANDLE hOwner)
{
    ADD_ATTR("输入图像", ATTRIBUT_TYPE_STRING);
    SET_ATTR_VAL("输入图像", "");
    ADD_ATTR("阈值", ATTRIBUT_TYPE_INT);
    SET_ATTR_INT("阈值", 128);
}
bool OnImageProc(MVP_HANDLE hOwner, unsigned char* ROIBuff, REGION_HANDLE hRegion)
{
    const char* p = GET_ATTR_VAL("输入图像");
    int t = GET_ATTR_INT("阈值");
    MVP_Printf("[MVP] score=%d img=%s", t > 100 ? 96 : 40, p ? p : "");
    return true;
}
"""
        wres = script_dom.script_write(
            compile_cfg,
            self.project_name,
            "golden_eval.c",
            content=script_src,
            encoding="gbk",
            verify=True,
            apply=True,
        )
        self.assertEqual(wres.returncode, 0, wres.text)

        img = self.root / "eval_img.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nEVAL")
        spec = {
            "evaluator": {"script": "golden_eval.c", "image_attr": "输入图像"},
            "cases": [
                {
                    "case_id": "img1",
                    "image_path": str(img),
                    "expect": {"status": "ok", "targets": {"score": {"target": 100, "tol": 10}}},
                    "baseline_observed": {"status": "ok", "metrics": {"score": 96}},
                }
            ],
        }
        buf_dom.buffer_baseline_set(
            compile_cfg,
            self.project_name,
            spec=json.dumps(spec, ensure_ascii=False),
            apply=True,
        )
        run_ok = buf_dom.buffer_baseline_run(compile_cfg, self.project_name)
        self.assertEqual(run_ok.returncode, 0, run_ok.text)
        self.assertEqual(run_ok.data["exec_mode"], "script")

        # Simulate developer modifying C script threshold down to 50 -> score=40 fails target 100+-10 and marks regressed!
        script_v2 = script_src.replace('SET_ATTR_INT("阈值", 128);', 'SET_ATTR_INT("阈值", 50);')
        wres2 = script_dom.script_write(
            compile_cfg,
            self.project_name,
            "golden_eval.c",
            content=script_v2,
            encoding="gbk",
            verify=True,
            apply=True,
        )
        self.assertEqual(wres2.returncode, 0, wres2.text)

        run_bad = buf_dom.buffer_baseline_run(
            compile_cfg,
            self.project_name,
        )
        self.assertEqual(run_bad.returncode, 1, run_bad.data)
        self.assertEqual(run_bad.data["regressed_cases"], ["img1"])

        # Restore v1 and verify --attr overrides SET_ATTR_INT inside main() without touching disk .c!
        script_dom.script_write(
            compile_cfg,
            self.project_name,
            "golden_eval.c",
            content=script_src,
            encoding="gbk",
            verify=True,
            apply=True,
        )
        ov_res = buf_dom.buffer_baseline_run(
            compile_cfg,
            self.project_name,
            attrs=["阈值=50"],
        )
        self.assertEqual(ov_res.returncode, 1, ov_res.data)
        self.assertEqual(ov_res.data["regressed_cases"], ["img1"])
        disk_text = (self.proj_dir / self.project_name / "golden_eval.c").read_bytes().decode("gbk")
        self.assertIn('SET_ATTR_INT("阈值", 128);', disk_text)

    def test_flow_foreach_and_repeat_early_stop(self) -> None:
        spec = {
            "vars": {"items": [10, 20, 30, 40]},
            "steps": [
                {
                    "id": "sweep",
                    "foreach": "${vars.items}",
                    "as": "val",
                    "break_when": "${loop.index} >= 1",
                    "steps": [
                        {"id": "step_memo", "args": ["memo", "set", "--project", self.project_name, "--text", "iter=${vars.val}"]},
                    ],
                },
                {
                    "id": "rep",
                    "repeat": 5,
                    "break_when": "${loop.iteration} == 2",
                    "steps": [
                        {"id": "ok_chk", "assert": "${loop.iteration} >= 1"},
                    ],
                },
            ],
        }
        res = flow_dom.flow_run(self.cfg, spec_json=json.dumps(spec, ensure_ascii=False))
        self.assertEqual(res.returncode, 0, res.text)
        sweep_res = next(r for r in res.data["results"] if r["id"] == "sweep")["data"]
        self.assertEqual(sweep_res["iterations_run"], 2)
        self.assertTrue(sweep_res["stopped_early"])
        self.assertEqual(sweep_res["stop_reason"], "break_when")
        rep_res = next(r for r in res.data["results"] if r["id"] == "rep")["data"]
        self.assertEqual(rep_res["iterations_run"], 2)

    def test_layered_memo_hints_and_validate_resources_and_webapi_repair(self) -> None:
        for args in [
            ["memo", "set", "--project", self.project_name, "--scope", "macro", "--tag", "decision", "--text", "宏观路线: 仅检测正面"],
            ["memo", "set", "--project", self.project_name, "--scope", "meso", "--tag", "warning", "--text", "中观连线: 必须连检测结果综合"],
            ["memo", "set", "--project", self.project_name, "--scope", "micro", "--target", "微调脚本.c", "--tag", "param", "--text", "微观红线: 二值阈值<=160"],
        ]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--local", "--min-json", "--bin-dir", str(self.bin_dir), "--project-dir", str(self.proj_dir), "--state-dir", str(self.state_dir), *args])
                self.assertEqual(rc, 0)

        def _call_cli(*argv: str) -> tuple[int, dict]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--local", "--min-json", "--bin-dir", str(self.bin_dir), "--project-dir", str(self.proj_dir), "--state-dir", str(self.state_dir), *argv])
            return rc, json.loads(buf.getvalue().strip())

        # Macro view -> project info surfaces only macro hint
        rc, d_info = _call_cli("project", "info", self.project_name)
        self.assertEqual(rc, 0)
        self.assertEqual(d_info["data"]["memo_level"], "macro")
        self.assertTrue(any("宏观路线" in h["text"] for h in d_info["data"]["memo_hints"]))
        self.assertFalse(any("微观红线" in h["text"] for h in d_info["data"]["memo_hints"]))

        # Micro view -> script read surfaces micro hint for matching script target
        (self.proj_dir / self.project_name / "微调脚本.c").write_bytes(b"// test\n")
        rc, d_scr = _call_cli("script", "read", "微调脚本.c", "--project", self.project_name)
        self.assertEqual(rc, 0)
        self.assertEqual(d_scr["data"]["memo_level"], "micro")
        self.assertTrue(any("微观红线" in h["text"] for h in d_scr["data"]["memo_hints"]))
        self.assertFalse(any("宏观路线" in h["text"] for h in d_scr["data"]["memo_hints"]))

        # Meso view -> comp set preview surfaces meso hint
        from vision_cli import xml_store as xs
        (self.proj_dir / self.project_name / "dummy.txt").write_text("ok", encoding="utf-8")
        p_cur = self.proj_dir / f"{self.project_name}.xml"
        p_cur.write_bytes(xs.recalc_verify_len('<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n' + xs._BLANK_MANAGER).encode("utf-8"))
        rc, d_comp = _call_cli("comp", "set", self.project_name, "组件管理器.产品型号=VS300")
        self.assertEqual(rc, 0)
        self.assertEqual(d_comp["data"]["memo_level"], "meso")
        self.assertTrue(any("中观连线" in h["text"] for h in d_comp["data"]["memo_hints"]))

        # Doctor + WebApi repair + validate --with-resources
        fake_src = self.bin_dir / "VisionCLI" / "Com_dll" / "WebApi.dll"
        fake_src.parent.mkdir(parents=True, exist_ok=True)
        fake_src.write_bytes(b"MZ" + b"\x00" * 2048)

        proj_res = proj_dom.project_new(self.cfg, "ResProj", with_webapi=False, apply=True)
        self.assertTrue(proj_res.data["applied"])
        pfile = self.proj_dir / "ResProj.xml"
        updated_txt = xs.read_text(pfile).replace("BasePackage;PowerCV;TCCScript;", "WebApi;")
        pfile.write_bytes(xs.recalc_verify_len(updated_txt).encode("utf-8"))

        val_struct = proj_dom.project_validate(self.cfg, "ResProj", strict=True, with_resources=False)
        self.assertEqual(val_struct.returncode, 0, val_struct.text)
        # Native-first: a missing WebApi.dll is a compatibility warning, not a
        # required-resource failure.
        self.assertTrue(val_struct.data["resources_ready"])

        val_full = proj_dom.project_validate(self.cfg, "ResProj", strict=True, with_resources=True)
        self.assertEqual(val_full.returncode, 0, val_full.text)
        self.assertEqual(val_full.data["missing_resources"], [])
        res_list = proj_dom.project_resources(self.cfg, "ResProj")
        self.assertTrue(any(
            e.get("status") == "optional-missing" and "WebApi" in str(e.get("path"))
            for e in res_list.data["entries"]
        ))

        rep = doctor_dom.doctor_repair_webapi(self.cfg, apply=True)
        self.assertTrue(rep.data["applied"])
        self.assertTrue((self.com_dir / "WebApi.dll").is_file())

        val_after = proj_dom.project_validate(self.cfg, "ResProj", strict=True, with_resources=True)
        self.assertEqual(val_after.returncode, 0, val_after.text)

    def test_host_mode_golden_baseline_and_daemon_autostart_preview_and_stale_fp(self) -> None:
        fp = daemon_mod.compute_code_fingerprint()
        self.assertTrue(fp)
        from vision_cli.domains import daemon as daemon_dom
        auto_prev = daemon_dom.daemon_install_autostart(self.cfg, apply=False)
        self.assertFalse(auto_prev.data["applied"])
        self.assertEqual(auto_prev.data["run_level"], "HIGHEST")
        self.assertIn("HIGHEST", " ".join(auto_prev.data["schtasks_argv"]))

        cam_img_dir = self.root / "cam_seed"
        cam_img_dir.mkdir(parents=True, exist_ok=True)
        golden_img = cam_img_dir / "part1.png"
        golden_img.write_bytes(b"\x89PNG\r\n\x1a\nHOST")

        from vision_cli import xml_store as xs
        xml_txt = xs.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            + xs._BLANK_MANAGER
            + f'<Component name="虚拟相机设备-1" type="2">\r\n<图像文件夹路径 type="6">\r\n<Val>{cam_img_dir}</Val>\r\n</图像文件夹路径>\r\n</Component>\r\n'
        )
        (self.proj_dir / "HostProj.xml").write_text(xml_txt, encoding="utf-8")

        spec = {
            "evaluator": {"mode": "host"},
            "cases": [
                {
                    "case_id": "h1",
                    "image_path": str(golden_img),
                    "expect": {"status": "ok", "targets": {"检测器.得分": {"target": 95, "tol": 5}}},
                }
            ],
        }
        buf_dom.buffer_baseline_set(self.cfg, "HostProj", spec=json.dumps(spec, ensure_ascii=False), apply=True)

        fake_eval = CommandResult(
            data={"frames": [{"attrs": {"检测器.得分": 96.0, "判定结果": "合格"}}]},
            text="ok",
        )
        with mock.patch("vision_cli.xml_store.holder_names", return_value=[]):
            with mock.patch("vision_cli.domains.host.host_eval", return_value=fake_eval) as m_eval:
                res = buf_dom.buffer_baseline_run(self.cfg, "HostProj", mode="host")
        self.assertEqual(res.returncode, 0, res.text)
        self.assertEqual(res.data["exec_mode"], "host")
        self.assertEqual(m_eval.call_count, 1)

    def test_custom_memo_triggers_per_memo_and_layer_config(self) -> None:
        from vision_cli.domains import memo as memo_dom

        def _call_cli(*argv: str) -> tuple[int, dict]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([
                    "--local", "--min-json",
                    "--bin-dir", str(self.bin_dir),
                    "--project-dir", str(self.proj_dir),
                    "--state-dir", str(self.state_dir),
                    *argv,
                ])
            return rc, json.loads(buf.getvalue().strip())

        # 1. Per-memo custom trigger_ops: trigger on buffer.baseline_show specifically!
        memo_dom.memo_set(
            self.cfg,
            project=self.project_name,
            tag="warning",
            trigger_ops=["buffer.baseline_*"],
            text="跑回归前请确认样品表面已清洁",
        )
        buf_dom.buffer_baseline_set(
            self.cfg,
            self.project_name,
            spec=json.dumps({
                "cases": [{"case_id": "c1", "image_path": str(self.root / "x.png"), "expect": {"status": "ok"}}]
            }),
            apply=True,
        )
        rc, d_show = _call_cli("buffer", "baseline-show", self.project_name)
        self.assertEqual(rc, 0)
        self.assertEqual(d_show["data"]["memo_level"], "custom_trigger")
        self.assertTrue(any("已清洁" in h["text"] for h in d_show["data"]["memo_hints"]))

        # 2. Customize layer trigger rules: add comp.list into macro for this project, then reset!
        memo_dom.memo_set(
            self.cfg,
            project=self.project_name,
            scope="macro",
            tag="decision",
            text="工程宏观备注: 全流程禁止自动保存原图",
        )
        shown = memo_dom.memo_triggers_show(self.cfg, project=self.project_name)
        self.assertIn("project.info", shown.data["effective_rules"]["macro"])

        upd = memo_dom.memo_triggers_set(
            self.cfg,
            project=self.project_name,
            macro="comp.list",
            micro="",
            apply=True,
        )
        self.assertEqual(upd.data["effective_rules"]["macro"], ["comp.list"])
        self.assertEqual(upd.data["effective_rules"]["micro"], [])

        rc, d_comp_list = _call_cli("comp", "list", self.project_name)
        self.assertEqual(rc, 0)
        self.assertEqual(d_comp_list["data"]["memo_level"], "macro")
        self.assertTrue(any("全流程禁止自动保存原图" in h["text"] for h in d_comp_list["data"]["memo_hints"]))

        # Reset restores factory defaults
        rst = memo_dom.memo_triggers_set(self.cfg, project=self.project_name, reset=True, apply=True)
        self.assertIn("project.info", rst.data["effective_rules"]["macro"])


if __name__ == "__main__":
    unittest.main()
