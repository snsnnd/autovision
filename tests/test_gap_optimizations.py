# -*- coding: utf-8 -*-
"""实测痛点清单（停平台锯齿 / 撞号 / 批量改参 / 取图 / 回写）的回归契约。"""
import contextlib
import io
import json
import tempfile
import unittest
import zlib
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from mvpcli import (attrops, catalog, cfgio, cli, editops, errors, mvpops, monitorops, paths, persistops, procs, projectops, qappops)


def _project(body: str) -> str:
    return projectops.mvp.recalc_verify_len(
        '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n' + body)


_MGR = ('<Component name="组件管理器" type="2">\r\n'
        '<已使用的库文件 type="1">\r\n<Val>BasePackage;</Val>\r\n<UILevel>0</UILevel>\r\n'
        '</已使用的库文件>\r\n'
        '<工程界面的组件 type="1">\r\n<Val></Val>\r\n<UILevel>0</UILevel>\r\n'
        '</工程界面的组件>\r\n</Component>\r\n')


def _prop(name: str, value: str) -> str:
    return ('<%s type="1">\r\n<Val>%s</Val>\r\n<UILevel>0</UILevel>\r\n</%s>\r\n'
            % (name, value, name))


class _TempProject(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        for attr, value in (("ROOT", self.root), ("PROJECT_DIR", self.projects),
                            ("BACKUP_DIR", self.root / "backups"),
                            ("JOBS_DIR", self.root / "jobs")):
            p = patch.object(paths, attr, value)
            p.start()
            self.addCleanup(p.stop)
        for target, value in ((projectops.guard, "holder_names"),
                              (projectops, "holder_names")):
            p = patch.object(target, value, return_value=[])
            p.start()
            self.addCleanup(p.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def write(self, body: str, name: str = "fixture") -> Path:
        path = self.projects / (name + ".xml")
        path.write_bytes(_project(body).encode("utf-8"))
        return path

    def text(self, name: str = "fixture") -> str:
        return projectops.read_text(self.projects / (name + ".xml"))


# ---------------------------------------------------------------- 1. 停止确认框
class StopPromptContracts(unittest.TestCase):
    def _fake(self):
        return type("P", (), {"pid": 42})()

    def test_prompt_without_choice_returns_3_instead_of_waiting(self):
        with patch.object(procs, "running", return_value=[self._fake()]), \
             patch.object(procs, "_close_windows", return_value=1), \
             patch.object(procs, "save_prompt",
                          return_value=(99, "MVPlatform", {"是(Y)": 11, "否(N)": 12})), \
             patch.object(procs, "click_button") as click:
            self.assertEqual(procs.stop("mvp", timeout=30), 3)
        click.assert_not_called()

    def test_discard_clicks_no_button_and_exits(self):
        with patch.object(procs, "running",
                          side_effect=[[self._fake()], [self._fake()], []]), \
             patch.object(procs, "_close_windows", return_value=1), \
             patch.object(procs, "save_prompt",
                          return_value=(99, "MVPlatform", {"是(Y)": 11, "否(N)": 12})), \
             patch.object(procs, "click_button", return_value=True) as click:
            self.assertEqual(procs.stop("mvp", timeout=5, save=False), 0)
        click.assert_called_once_with(12)

    def test_save_clicks_yes_button(self):
        with patch.object(procs, "running",
                          side_effect=[[self._fake()], [self._fake()], []]), \
             patch.object(procs, "_close_windows", return_value=1), \
             patch.object(procs, "save_prompt",
                          return_value=(99, "MVPlatform", {"是(Y)": 11, "否(N)": 12})), \
             patch.object(procs, "click_button", return_value=True) as click:
            self.assertEqual(procs.stop("mvp", timeout=5, save=True), 0)
        click.assert_called_once_with(11)

    def test_save_choice_falls_back_to_dialog_ids(self):
        with patch.object(procs, "click_button", return_value=True), \
             patch.object(procs, "dlg_item", return_value=7) as item:
            procs._click_save_choice(1, {"取消": 3}, save=False)
        item.assert_called_once_with(1, procs.IDNO)


# ---------------------------------------------------------------- 6. 编号唯一
class NumberUniquenessContracts(_TempProject):
    BODY = (_MGR
            + '<Component name="图像检测器" type="2">\r\n'
            + _prop("创建的组件", "图像检测器-5;")
            + '</Component>\r\n'
            + '<Component name="图像检测器-5" type="2">\r\n</Component>\r\n'
            + '<Component name="边缘测量工具-6" type="2">\r\n</Component>\r\n')

    def test_comp_add_rejects_number_used_by_other_type(self):
        self.write(self.BODY)
        before = self.text()
        with self.assertRaises(SystemExit) as cm:
            editops.comp_add("fixture", "图像检测器", as_name="图像检测器-6")
        self.assertIn("编号", str(cm.exception))
        self.assertIn("边缘测量工具-6", str(cm.exception))
        self.assertEqual(self.text(), before)

    def test_comp_add_auto_number_skips_all_used_numbers(self):
        self.write(self.BODY)
        self.assertEqual(editops.comp_add("fixture", "图像检测器", apply=True), 0)
        # 自动分配取“最小空闲编号”，不是最大值+1（5/6 已占用 -> 1）
        self.assertIn('<Component name="图像检测器-1"', self.text())

    def test_validate_warns_but_does_not_fail_on_duplicate_numbers(self):
        text = _project(self.BODY + '<Component name="槽位连接线-5" type="2">\r\n</Component>\r\n')
        ok, msgs = projectops.validate_text(text)
        self.assertTrue(ok)
        self.assertTrue(any("编号重复" in m for m in msgs))




# ---------------------------------------------------------------- 1a. 当前宿主 schema 预检
class RuntimePreflightContracts(unittest.TestCase):
    def test_preflight_uses_current_same_type_instance(self):
        block = '<Component name="图像检测器-1" type="2">' + _prop("版本属性", "旧值") + '</Component>'
        with patch.object(attrops, "component_names_data",
                          return_value=("http://127.0.0.1:8090/mvp/", ["图像检测器-9"])), \
             patch.object(attrops, "component_info_data", return_value={
                 "版本属性": {"value": "新值", "type": 1, "range": "0-9"},
                 "新属性": {"value": "默认", "type": 1, "range": ""},
             }) as info:
            result = editops._runtime_preflight("图像检测器", block)
        self.assertEqual(result["instance"], "图像检测器-9")
        self.assertEqual(result["runtime_only"], ["新属性"])
        info.assert_called_once_with("http://127.0.0.1:8090/mvp/", "图像检测器-9")

    def test_preflight_rejects_template_property_missing_in_runtime(self):
        block = '<Component name="图像检测器-1" type="2">' + _prop("旧属性", "旧值") + '</Component>'
        with patch.object(attrops, "component_names_data",
                          return_value=("http://127.0.0.1:8090/mvp/", ["图像检测器-9"])), \
             patch.object(attrops, "component_info_data", return_value={}):
            with self.assertRaisesRegex(SystemExit, "旧属性"):
                editops._runtime_preflight("图像检测器", block)

class PersistContracts(_TempProject):
    BODY = (_MGR
            + '<Component name="边缘测量工具-1" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n')

    def test_record_then_apply_writes_xml_and_clears_plan(self):
        self.write(self.BODY)
        persistops.record("fixture", ["边缘测量工具-1.最小边缘强度=25"])
        self.assertTrue(persistops.has_pending("fixture"))
        self.assertEqual(persistops.apply_pending("fixture", apply=True), 0)
        self.assertIn("<Val>25</Val>", self.text())
        self.assertFalse(persistops.has_pending("fixture"))

    def test_record_merges_same_attribute(self):
        self.write(self.BODY)
        persistops.record("fixture", ["边缘测量工具-1.最小边缘强度=20"])
        persistops.record("fixture", ["边缘测量工具-1.最小边缘强度=30"])
        info = json.loads(persistops.pending_path("fixture").read_text(encoding="utf-8"))
        self.assertEqual(info["pairs"], ["边缘测量工具-1.最小边缘强度=30"])

    def test_bad_key_aborts_without_writing(self):
        self.write(self.BODY)
        before = self.text()
        persistops.record("fixture", ["不存在的组件-9.最小边缘强度=20"])
        with self.assertRaises(SystemExit):
            persistops.apply_pending("fixture", apply=True)
        self.assertEqual(self.text(), before)
        self.assertTrue(persistops.has_pending("fixture"))

    def test_export_produces_batch_plan(self):
        self.write(self.BODY)
        persistops.record("fixture", ["边缘测量工具-1.最小边缘强度=30"])
        dest = self.root / "plan.json"
        self.assertEqual(persistops.export("fixture", str(dest)), 0)
        ops = json.loads(dest.read_text(encoding="utf-8"))
        self.assertEqual(ops, [{"op": "set", "key": "边缘测量工具-1.最小边缘强度",
                                "value": "30"}])

    def test_apply_pending_refuses_while_platform_holds_project(self):
        self.write(self.BODY)
        persistops.record("fixture", ["边缘测量工具-1.最小边缘强度=25"])
        with patch.object(projectops, "holder_names", return_value=["MVPlatform"]):
            with self.assertRaises(SystemExit) as cm:
                persistops.apply_pending("fixture", apply=True)
        self.assertIn("持有", str(cm.exception))

    def test_attr_set_persist_records_after_readback_ok(self):
        calls = [(200, "OK", "text/plain"), (200, {"attrVals": ["1"]}, "application/json")]
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post", side_effect=calls):
            attrops.set_attrs(None, ["组件.属性=1"], persist_project="fixture")
        self.assertTrue(persistops.has_pending("fixture"))


# ---------------------------------------------------------------- 2a. 审计修复：读回/启动参数/编码/JSON
class AuditFixContracts(unittest.TestCase):
    def test_attr_write_readback_failure_is_not_success(self):
        calls = [(200, "OK", "text/plain"), SystemExit("WebApi 断开")]
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post", side_effect=calls):
            with self.assertRaises(SystemExit) as cm:
                attrops.set_attrs(None, ["组件.属性=1"])
        self.assertIn("读回确认失败", str(cm.exception))

    def test_attr_write_readback_runtime_failure_keeps_exit_code_5(self):
        calls = [(200, "OK", "text/plain"), errors.RuntimeFailure("WebApi 断开")]
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post", side_effect=calls):
            with self.assertRaises(errors.RuntimeFailure) as cm:
                attrops.set_attrs(None, ["组件.属性=1"])
        self.assertIn("读回确认失败", str(cm.exception))

    def test_auto_discovery_failure_is_runtime_failure(self):
        with patch.object(attrops, "discover", side_effect=SystemExit("没有 WebApi")):
            with self.assertRaises(errors.RuntimeFailure) as cm:
                attrops._need_url(None)
        self.assertIn("没有 WebApi", str(cm.exception))

        args = Namespace(app="mvp", project="fixture", autorun=True, run=False,
                          args=[], dry_run=True)
        with patch.object(mvpops, "start_project") as start:
            self.assertEqual(cli._do_start(args), 2)
        start.assert_not_called()

    def test_cfg_values_are_xml_escaped(self):
        text = '<Value><Val>old</Val></Value><Attr value="old"/>'
        changed = cfgio.set_tag(text, "Value", "A&B<C>")
        self.assertIn("A&amp;B&lt;C&gt;", changed)
        changed = cfgio.set_tag(changed, "Attr", 'A&B"C')
        self.assertIn('value="A&amp;B&quot;C"', changed)

    def test_qapp_json_fallback_warning_goes_to_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "20260101.csv"
            path.write_bytes("t\\tm\\tu\\tc\\n".encode("gbk"))
            out, err = io.StringIO(), io.StringIO()
            with patch.object(qappops, "_qapp_csv_files", return_value=[path]), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(qappops.log_csv(None, None, None, None, 0, True), 0)
            json.loads(out.getvalue())
            self.assertIn("改用最新", err.getvalue())

    def test_monitor_json_profile_warning_goes_to_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing-profile.json")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                prof = monitorops._load_profile(missing, as_json=True)
            self.assertIn("expect", prof)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("没有 profile", err.getvalue())


class SnapToolContracts(unittest.TestCase):
    def test_tool_candidates_prefer_output_image_then_any_image(self):
        cands = snapops_candidates(["曝光", "结果图像", "输出图像", "触发"])
        self.assertEqual(cands, ["输出图像", "结果图像"])

    def test_detector_candidates_fall_back_to_any_image_attribute(self):
        # 检测器的 输出图像 常只是选择参数，所以其它“图像”属性也进候选
        self.assertEqual(snapops_candidates(["结果图像"], tool=False), ["结果图像"])
        self.assertEqual(snapops_candidates(["曝光", "触发"], tool=False), [])
        self.assertEqual(snapops_candidates(["结果图像", "输出图像"], tool=False),
                         ["输出图像", "结果图像"])

    def test_png_encoder_is_lossless_and_decodable(self):
        data = bytes([0, 255, 10, 20])
        png = snapops_png(2, 2, 1, data)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(png.endswith(b"IEND\xaeB`\x82"))
        body = png[png.index(b"IDAT") + 4:]
        idat = body[:body.index(b"IEND") - 8]
        raw = zlib.decompress(idat)
        self.assertEqual(raw, b"\x00\x00\xff" + b"\x00\x0a\x14")

    def test_bgr24_is_converted_to_rgb(self):
        png = snapops_png(1, 1, 3, bytes([1, 2, 3]))     # B,G,R
        body = png[png.index(b"IDAT") + 4:]
        raw = zlib.decompress(body[:body.index(b"IEND") - 8])
        self.assertEqual(raw, b"\x00\x03\x02\x01")

    def test_png_output_suffix_is_forced(self):
        self.assertTrue(snapops_path("图像检测器-3.输出图像", "BGR24", True, None).endswith(".png"))


def snapops_candidates(avail, tool=True):
    from mvpcli import snapops
    return snapops._image_candidates(avail, None, tool)


def snapops_png(w, h, ch, data):
    from mvpcli import snapops
    return snapops.png_bytes(w, h, ch, data)


def snapops_path(name, fmt, png, out):
    from mvpcli import snapops
    return snapops._image_path(name, fmt, png, out)


# ---------------------------------------------------------------- 5. 空工程带 WebApi
class BlankWithWebApiContracts(_TempProject):
    TEMPLATE = (_MGR
                + '<Component name="WebApi服务" type="2">\r\n'
                + _prop("创建的组件", "WebApi服务-4;")
                + '</Component>\r\n'
                + '<Component name="WebApi服务-4" type="2">\r\n'
                + _prop("端口号", "8090")
                + '</Component>\r\n')

    def test_blank_includes_webapi_service_with_autostart(self):
        self.write(self.TEMPLATE, name="webapi")
        self.assertEqual(projectops.create_blank("fresh", apply=True), 0)
        s = self.text("fresh")
        self.assertIn('<Component name="WebApi服务-1"', s)
        self.assertIn("<启动服务", s)
        self.assertIn("<Val>true</Val>", s)
        self.assertIn("WebApi服务-1;", s)
        ok, msgs = projectops.validate_file(self.projects / "fresh.xml")
        self.assertTrue(ok, msgs)

    def test_blank_without_template_still_succeeds(self):
        self.assertEqual(projectops.create_blank("fresh", apply=True), 0)
        self.assertNotIn("WebApi服务", self.text("fresh"))

    def test_no_webapi_flag_skips_seeding(self):
        self.write(self.TEMPLATE, name="webapi")
        self.assertEqual(projectops.create_blank("fresh", apply=True, webapi=False), 0)
        self.assertNotIn("WebApi服务", self.text("fresh"))


# ---------------------------------------------------------------- 7. 批量改参
class BatchToolSetContracts(_TempProject):
    BODY = (_MGR
            + '<Component name="图像检测器-11" type="2">\r\n'
            + _prop("图像处理对象列表", "边缘测量工具-1;边缘测量工具-2;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具-1" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具-2" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n')

    def test_all_tools_single_write(self):
        self.write(self.BODY)
        self.assertEqual(mvpops.tool_set("fixture", "最小边缘强度", "30", True,
                                         all_tools=True), 0)
        s = self.text()
        self.assertEqual(s.count("<Val>30</Val>"), 2)
        self.assertEqual(s.count("<Val>10</Val>"), 0)

    def test_select_limits_targets(self):
        self.write(self.BODY)
        self.assertEqual(mvpops.tool_set("fixture", "最小边缘强度", "40", True,
                                         select=r"工具-2$"), 0)
        mvp = projectops.mvp
        s = self.text()
        self.assertEqual(mvp.get_prop(mvp.block(s, "边缘测量工具-1"), "最小边缘强度"), "10")
        self.assertEqual(mvp.get_prop(mvp.block(s, "边缘测量工具-2"), "最小边缘强度"), "40")

    def test_missing_attribute_is_skipped_and_reported(self):
        self.write(self.BODY.replace(_prop("最小边缘强度", "10"),
                                     _prop("其他属性", "10"), 1))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mvpops.tool_set("fixture", "最小边缘强度", "40", True, all_tools=True)
        self.assertEqual(rc, 0)
        self.assertIn("跳过 边缘测量工具-1", buf.getvalue())
        self.assertIn("目标 1 个，跳过 1 个", buf.getvalue())
        mvp = projectops.mvp
        s = self.text()
        self.assertEqual(mvp.get_prop(mvp.block(s, "边缘测量工具-2"), "最小边缘强度"), "40")
        self.assertEqual(mvp.get_prop(mvp.block(s, "边缘测量工具-1"), "其他属性"), "10")

    def test_all_targets_missing_attribute_is_an_error_with_props(self):
        self.write(self.BODY.replace(_prop("最小边缘强度", "10"),
                                     _prop("其他属性", "10")))
        before = self.text()
        with self.assertRaises(SystemExit) as cm:
            mvpops.tool_set("fixture", "最小边缘强度", "40", True, all_tools=True)
        self.assertIn("整批未执行", str(cm.exception))
        self.assertIn("现有属性", str(cm.exception))
        self.assertEqual(self.text(), before)


class AttrSelectContracts(unittest.TestCase):
    def test_select_expands_pairs_per_component(self):
        with patch.object(attrops, "_post",
                          return_value=(200, {"compNames": ["边缘测量工具-1", "图像检测器-2"]}, "")):
            pairs = attrops.resolve_pairs("http://127.0.0.1:1/mvp/", ["最小边缘强度=25"],
                                          select="边缘测量工具")
        self.assertEqual(pairs, ["边缘测量工具-1.最小边缘强度=25"])

    def test_select_rejects_prefixed_attribute(self):
        with patch.object(attrops, "_post",
                          return_value=(200, {"compNames": ["边缘测量工具-1"]}, "")):
            with self.assertRaises(SystemExit):
                attrops.resolve_pairs("http://127.0.0.1:1/mvp/",
                                      ["边缘测量工具-1.最小边缘强度=25"],
                                      select="边缘测量工具")


class ToolingOneStepContracts(_TempProject):
    """实测报告 B1/C1：工具实例要一步建成，且不该被登记到画布。"""

    BODY = (_MGR
            + '<Component name="图像检测器-3" type="2">\r\n'
            + _prop("图像处理对象列表", "边缘测量工具-2;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具" type="2">\r\n'
            + _prop("创建的组件", "边缘测量工具-2;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具-2" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n')

    def _canvas(self) -> str:
        s = self.text()
        return projectops.mvp.get_prop(projectops.mvp.block(s, "组件管理器"), "工程界面的组件")

    def test_comp_add_tool_type_does_not_enter_canvas(self):
        self.write(self.BODY)
        self.assertEqual(editops.comp_add("fixture", "边缘测量工具", apply=True), 0)
        self.assertNotIn("边缘测量工具-1", self._canvas())
        self.assertIn("<Component name=\"边缘测量工具-1\"", self.text())

    def test_canvas_flag_can_force_registration(self):
        self.write(self.BODY)
        self.assertEqual(editops.comp_add("fixture", "边缘测量工具", apply=True,
                                          canvas=True), 0)
        self.assertIn("边缘测量工具-1", self._canvas())

    def test_tool_add_from_project_creates_list_and_mounts(self):
        self.write(_MGR + '<Component name="图像检测器-3" type="2">\r\n</Component>\r\n')
        src = self.projects / "src.xml"
        src.write_bytes(_project(
            _MGR
            + '<Component name="边缘测量工具" type="2">\r\n'
            + _prop("创建的组件", "边缘测量工具-7;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具-7" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n').encode("utf-8"))
        rc = editops.tool_add("fixture", "图像检测器-3", "边缘测量工具",
                              apply=True, from_project="src")
        self.assertEqual(rc, 0)
        mvp = projectops.mvp
        blk = mvp.block(self.text(), "图像检测器-3")
        self.assertEqual(mvp.get_prop(blk, "图像处理对象列表"), "边缘测量工具-1;")
        self.assertIn("<Component name=\"边缘测量工具-1\"", self.text())

    def test_comp_add_auto_tools_copies_external_dependencies(self):
        self.write(_MGR + '<Component name="图像检测器-3" type="2">\r\n'
                   + '</Component>\r\n')
        src = self.projects / "src.xml"
        src.write_bytes(_project(
            _MGR
            + '<Component name="图像检测器" type="2">\r\n'
            + _prop("创建的组件", "图像检测器-7;")
            + '</Component>\r\n'
            + '<Component name="图像检测器-7" type="2">\r\n'
            + _prop("图像处理对象列表", "边缘测量工具-7;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具" type="2">\r\n'
            + _prop("创建的组件", "边缘测量工具-7;")
            + '</Component>\r\n'
            + '<Component name="边缘测量工具-7" type="2">\r\n'
            + _prop("最小边缘强度", "10")
            + '</Component>\r\n').encode("utf-8"))
        rc = editops.comp_add("fixture", "图像检测器", apply=True,
                              from_project="src", auto_tools=True)
        self.assertEqual(rc, 0)
        s = self.text()
        detector = projectops.mvp.block(s, "图像检测器-1")
        self.assertEqual(projectops.mvp.get_prop(detector, "图像处理对象列表"),
                         "边缘测量工具-2;")
        self.assertIn('<Component name="边缘测量工具-2"', s)
        self.assertNotIn("边缘测量工具-7;", projectops.mvp.get_prop(
            detector, "图像处理对象列表"))


class CompSetPairsContracts(_TempProject):
    BODY = (_MGR
            + '<Component name="边缘测量工具-1" type="2">\r\n'
            + _prop("最小边缘强度", "10") + _prop("边缘数下限", "1")
            + '</Component>\r\n')

    def test_pairs_are_written_in_one_backup(self):
        self.write(self.BODY)
        rc = cli._comp_set(Namespace(name="fixture", key=None, value=None, apply=True,
                                     pairs=["边缘测量工具-1.最小边缘强度=20",
                                            "边缘测量工具-1.边缘数下限=2"]))
        self.assertEqual(rc, 0)
        s = self.text()
        self.assertIn("<Val>20</Val>", s)
        backups = list(paths.BACKUP_DIR.rglob("manifest.json"))
        self.assertEqual(len(backups), 1, "一次 --pairs 只应产生一次备份")

    def test_single_pair_style_still_works(self):
        self.write(self.BODY)
        rc = cli._comp_set(Namespace(name="fixture", key="边缘测量工具-1.边缘数下限",
                                     value="3", apply=True, pairs=None))
        self.assertEqual(rc, 0)
        self.assertIn("<Val>3</Val>", self.text())

    def test_mixed_forms_rejected(self):
        with self.assertRaises(SystemExit):
            cli._comp_set(Namespace(name="fixture", key="a.b", value=None, apply=False,
                                    pairs=["a.b=1"]))


class WaitAndDiagnoseContracts(unittest.TestCase):
    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def test_wait_returns_zero_when_value_changes(self):
        calls = [(200, {"attrVals": ["5"]}, ""), (200, {"attrVals": ["6"]}, "")]
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post", side_effect=calls):
            self.assertEqual(attrops.wait_attribute(None, "图像检测器-3.处理帧数", timeout=2), 0)

    def test_wait_timeout_is_reported_as_failure(self):
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post",
                          return_value=(200, {"attrVals": ["5"]}, "")):
            self.assertEqual(attrops.wait_attribute(None, "a.b", timeout=0.2, interval=0.05), 4)

    def test_empty_image_notes_expose_selector_values_and_counters(self):
        calls = [(200, {"attrVals": ["处理结果图"]}, ""), (200, {"attrVals": ["0"]}, "")]
        with patch.object(attrops, "_post", side_effect=calls):
            notes = snapops_notes("http://127.0.0.1:1/mvp/", "图像检测器-3",
                                  ["输出图像", "发送帧数"])
        text = "\n".join(notes)
        self.assertIn("输出图像=处理结果图", text)
        self.assertIn("发送帧数=0", text)
        self.assertIn("启停开关", text)

    def test_bring_on_screen_without_window_returns_none(self):
        with patch.object(procs, "main_window", return_value=None):
            self.assertIsNone(procs.bring_on_screen("mvp"))

    def test_offscreen_detection_covers_hidden_desktop_coords(self):
        # 实测 MVPlatform 会落在 (-21333,-21333)，不能只认 -32000
        self.assertTrue(procs.is_offscreen((-21333, -21333, -21175, -21307)))
        self.assertTrue(procs.is_offscreen((-32000, -31930, -31800, -31850)))
        self.assertTrue(procs.is_offscreen((0, 0, -10, 100)))
        self.assertFalse(procs.is_offscreen((40, 40, 1320, 840)))
        self.assertFalse(procs.is_offscreen((-50, 0, 900, 700)))


def snapops_notes(base, comp, avail):
    from mvpcli import snapops
    return snapops._empty_image_notes(base, comp, avail)


# ---------------------------------------------------------------- 8. shell
class ShellContracts(unittest.TestCase):
    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def test_split_keeps_windows_paths_and_quotes(self):
        self.assertEqual(cli._split('mvp comp get 工程 组件.属性'), ["mvp", "comp", "get", "工程", "组件.属性"])
        self.assertEqual(cli._split('mvp script demo Com_dll\\demo.c'), ["mvp", "script", "demo", "Com_dll\\demo.c"])
        self.assertEqual(cli._split('mvp comp set a "组件 1.属性" 1'),
                         ["mvp", "comp", "set", "a", "组件 1.属性", "1"])

    def test_shell_runs_file_commands_in_process(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Path(tmp.name) / "cmds.txt"
        f.write_text("# 注释\nabout\nexit\n", encoding="utf-8")
        self.assertEqual(cli._shell(Namespace(file=str(f))), 0)


if __name__ == "__main__":
    unittest.main()
