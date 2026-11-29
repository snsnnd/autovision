import contextlib
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mvpcli import paths, projectops

mvp = projectops.mvp


def project_text(value="原值"):
    return mvp.recalc_verify_len(
        '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
        '<Component name="定时触发器-1" type="2">\r\n'
        '<定时间隔(ms) type="1"><Val>' + value + '</Val></定时间隔(ms)>\r\n'
        '</Component>\r\n'
    )


class ProjectFormatTests(unittest.TestCase):
    def test_length_is_gbk_not_utf8(self):
        text = project_text()
        self.assertEqual(projectops.verify_len_of(text), len(text.encode("gbk")))
        self.assertNotEqual(len(text.encode("utf-8")), len(text.encode("gbk")))
        self.assertTrue(projectops.validate_text(text)[0])

    def test_recalculation_is_idempotent(self):
        text = project_text()
        self.assertEqual(text, mvp.recalc_verify_len(text))

    def test_duplicate_length_field_rejected(self):
        with self.assertRaises(AssertionError):
            mvp.recalc_verify_len(project_text() + '<VerifyFileLen>0</VerifyFileLen>')

    def test_unrepresentable_gbk_rejected(self):
        with self.assertRaises(UnicodeEncodeError):
            project_text("\U0001f600")

    def test_duplicate_components_rejected(self):
        text = project_text()
        ok, messages = projectops.validate_text(text + mvp.block(text, "定时触发器-1"))
        self.assertFalse(ok)
        self.assertTrue(any("duplicate" in message for message in messages))

    def test_wrong_length_rejected(self):
        self.assertFalse(projectops.validate_text(project_text().replace("原值", "更长的值"))[0])

    def test_missing_length_rejected(self):
        self.assertFalse(projectops.validate_text('<Component name="x"></Component>')[0])

    def test_nested_same_slot_requires_parent_scope(self):
        text = ''.join('<Component name="%s">%s</Component>' %
                       (name, mvp.slot_node("触发发送槽", "原端:接收;")) for name in ("a", "b"))
        with self.assertRaises(AssertionError):
            mvp.route(text, "触发发送槽", "新端:接收;")
        parent = mvp.block(text, "a")
        changed = text.replace(parent, mvp.route(parent, "触发发送槽", "原端:接收;新端:接收;"), 1)
        self.assertEqual(mvp.block(text, "b"), mvp.block(changed, "b"))
        self.assertIn("原端:接收;新端:接收;", mvp.block(changed, "a"))

    def test_mixed_newlines_roundtrip(self):
        text = project_text().replace('</Component>\r\n', '</Component>\n')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.xml"
            written = mvp.write_project(path, text)
            self.assertEqual(path.read_bytes(), written.encode("utf-8"))
            self.assertEqual(projectops.read_text(path), written)

    def test_malformed_nesting_returns_invalid_instead_of_crashing(self):
        # Known defect: components() pops an empty stack even when counts match.
        text = '<VerifyFileLen>0000000000000000</VerifyFileLen></Component><Component name="x">'
        length = projectops.verify_len_of(text)
        text = text.replace("0000000000000000", "%016d" % length)
        self.assertFalse(projectops.validate_text(text)[0])


def semantic_component(name, props=None, children=""):
    body = "".join('<%s type="1"><Val>%s</Val></%s>\n' % (key, value, key)
                   for key, value in (props or {}).items())
    return '<Component name="%s" type="2">\n%s%s</Component>\n' % (name, body, children)


def semantic_project():
    blocks = [
        semantic_component("组件管理器", {"工程界面的组件": "相机-1;检测器-2;"}),
        semantic_component("相机", {"创建的组件": "相机-1;"}),
        semantic_component("相机-1", children=semantic_component(
            "图像发送槽", {"接收槽位列表": "检测器-2:图像接收槽;"})),
        semantic_component("检测器", {"创建的组件": "检测器-2;"}),
        semantic_component("检测器-2", {"图像处理对象列表": "颜色统计工具-3;"},
                           semantic_component("图像接收槽")),
        semantic_component("自定义工具工厂", {"创建的组件": "颜色统计工具-3;"}),
        semantic_component("颜色统计工具-3", {"阈值": "100"}),
        semantic_component("槽位连接线", {"创建的组件": "槽位连接线-4;"}),
        semantic_component("槽位连接线-4", {"发送槽位": "相机-1:图像发送槽",
                                          "接收槽位": "检测器-2:图像接收槽", "槽位类型": "1"}),
    ]
    return mvp.recalc_verify_len('<VerifyFileLen>0000000000000000</VerifyFileLen>\n'
                                + "".join(blocks))


def semantic_set(text, comp, prop, value):
    blk = mvp.block(text, comp)
    return mvp.recalc_verify_len(text.replace(blk, mvp.set_prop(blk, prop, value), 1))


class StrictProjectTests(unittest.TestCase):
    def assert_issue(self, text, needle):
        ok, messages = projectops.validate_text(text, strict=True)
        self.assertFalse(ok, messages)
        self.assertTrue(any(m.startswith("FAIL ") and needle in m for m in messages), messages)

    def test_complete_project_passes_with_static_scope_notice(self):
        ok, messages = projectops.validate_text(semantic_project(), strict=True)
        self.assertTrue(ok, messages)
        self.assertTrue(any("仅静态校验" in m for m in messages))

    def test_blank_manager_is_valid(self):
        ok, messages = projectops.validate_text(projectops.blank_text(), strict=True)
        self.assertTrue(ok, messages)

    def test_missing_manager_is_only_rejected_in_strict_mode(self):
        text = project_text()
        self.assertTrue(projectops.validate_text(text)[0])
        self.assert_issue(text, "缺少组件管理器")

    def test_duplicate_id_is_only_rejected_in_strict_mode(self):
        text = mvp.recalc_verify_len(semantic_project()
                                    + semantic_component("其他-1"))
        self.assertTrue(projectops.validate_text(text)[0])
        self.assert_issue(text, "编号重复")

    def test_unregistered_instance_is_rejected(self):
        text = semantic_set(semantic_project(), "相机", "创建的组件", "")
        self.assert_issue(text, "实例 相机-1 必须恰好被一个工厂登记")

    def test_two_factories_cannot_register_same_instance(self):
        text = mvp.recalc_verify_len(semantic_project()
                                    + semantic_component("另一个工厂", {"创建的组件": "相机-1;"}))
        self.assert_issue(text, "实例 相机-1 必须恰好被一个工厂登记")

    def test_factory_dangling_and_duplicate_references(self):
        for made, needle in (("不存在-9;", "引用不存在的组件"),
                             ("相机-1;相机-1;", "重复引用")):
            with self.subTest(made=made):
                self.assert_issue(semantic_set(semantic_project(), "相机", "创建的组件", made), needle)

    def test_canvas_dangling_and_duplicate_references(self):
        for canvas, needle in (("不存在-9;", "引用不存在的组件"),
                               ("相机-1;相机-1;", "重复引用"),
                               ("相机;", "引用了非实例")):
            with self.subTest(canvas=canvas):
                self.assert_issue(semantic_set(semantic_project(), "组件管理器", "工程界面的组件",
                                               canvas), needle)

    def test_tools_and_lines_are_not_canvas_components(self):
        for name, needle in (("颜色统计工具-3", "不应登记到工程画布"),
                             ("槽位连接线-4", "不应登记到工程画布")):
            with self.subTest(name=name):
                text = semantic_set(semantic_project(), "组件管理器", "工程界面的组件", name + ";")
                self.assert_issue(text, needle)

    def test_tool_list_dangling_and_duplicate_references(self):
        for tools, needle in (("不存在-9;", "引用不存在的组件"),
                              ("颜色统计工具-3;颜色统计工具-3;", "重复引用")):
            with self.subTest(tools=tools):
                self.assert_issue(semantic_set(semantic_project(), "检测器-2", "图像处理对象列表",
                                               tools), needle)

    def test_registered_non_canvas_service_is_valid(self):
        text = mvp.recalc_verify_len(semantic_project()
                                    + semantic_component("WebApi服务", {"创建的组件": "服务别名-5;"})
                                    + semantic_component("服务别名-5", {"启动服务": "true"}))
        ok, messages = projectops.validate_text(text, strict=True)
        self.assertTrue(ok, messages)

    def test_link_source_output_need_not_be_persisted(self):
        text = semantic_project().replace("<Val>100</Val>",
                                          "<Val>100</Val><LinkAttr>相机-1.运行时输出</LinkAttr>")
        ok, messages = projectops.validate_text(mvp.recalc_verify_len(text), strict=True)
        self.assertTrue(ok, messages)

    def test_bad_link_source_is_rejected(self):
        for source, needle in (("没有点号", "属性链接格式非法"),
                               ("不存在-9.输出", "属性链接源组件不存在")):
            with self.subTest(source=source):
                text = semantic_project().replace("<Val>100</Val>",
                                                  "<Val>100</Val><LinkAttr>%s</LinkAttr>" % source)
                self.assert_issue(mvp.recalc_verify_len(text), needle)

    def test_line_without_route_and_route_without_line_are_rejected(self):
        text = semantic_project()
        slot = mvp.child_block(mvp.block(text, "相机-1"), "图像发送槽")
        missing_route = mvp.recalc_verify_len(text.replace(slot, semantic_component("图像发送槽")))
        self.assert_issue(missing_route, "没有对应真实路由")
        line = mvp.block(text, "槽位连接线-4")
        missing_line = semantic_set(mvp.recalc_verify_len(text.replace(line, "")),
                                    "槽位连接线", "创建的组件", "")
        self.assert_issue(missing_line, "真实路由缺少画布连线")

    def test_routes_are_scoped_by_parent_even_when_slot_names_match(self):
        text = semantic_project()
        text += (semantic_component("相机B", {"创建的组件": "相机B-5;"})
                 + semantic_component("相机B-5", children=semantic_component("图像发送槽")))
        text = semantic_set(mvp.recalc_verify_len(text), "槽位连接线-4", "发送槽位", "相机B-5:图像发送槽")
        self.assert_issue(text, "没有对应真实路由")
        messages = projectops.connection_messages(text)
        self.assertTrue(any("相机-1:图像发送槽 -> 检测器-2:图像接收槽" in m
                            and "缺少画布连线" in m for m in messages), messages)

    def test_duplicate_route_and_duplicate_line_are_rejected(self):
        text = semantic_project()
        blk = mvp.block(text, "相机-1")
        route = mvp.get_prop(blk, "接收槽位列表")
        dup_route = mvp.recalc_verify_len(text.replace(blk, mvp.set_prop(blk, "接收槽位列表",
                                                                       route + route), 1))
        self.assert_issue(dup_route, "重复路由")
        dup_line = text + mvp.block(text, "槽位连接线-4").replace("槽位连接线-4", "槽位连接线-5")
        dup_line = semantic_set(mvp.recalc_verify_len(dup_line), "槽位连接线", "创建的组件",
                                "槽位连接线-4;槽位连接线-5;")
        self.assert_issue(dup_line, "重复画布连线")

    def test_dangling_endpoint_and_illegal_type_are_rejected(self):
        for prop, value, needle in (("接收槽位", "不存在-9:接收槽", "端点组件不存在"),
                                    ("接收槽位", "检测器-2:不存在", "端点槽位不存在"),
                                    ("发送槽位", "相机-1:不存在", "端点槽位不存在"),
                                    ("发送槽位", "格式错误", "端点格式非法"),
                                    ("槽位类型", "999", "槽位类型非法")):
            with self.subTest(prop=prop, value=value):
                self.assert_issue(semantic_set(semantic_project(), "槽位连接线-4", prop, value), needle)

    def test_unpersisted_receiver_slot_is_warn_not_failure(self):
        text = semantic_project()
        old = mvp.block(text, "检测器-2")
        new = semantic_component("检测器-2", {"图像处理对象列表": "颜色统计工具-3;"})
        text = mvp.recalc_verify_len(text.replace(old, new))
        ok, messages = projectops.validate_text(text, strict=True)
        self.assertTrue(ok, messages)
        self.assertTrue(any(m.startswith("WARN ") and "需运行时确认" in m for m in messages), messages)

    def test_receiver_slot_typo_in_route_is_rejected(self):
        text = semantic_project().replace("检测器-2:图像接收槽;", "检测器-2:不存在;")
        self.assert_issue(mvp.recalc_verify_len(text), "端点槽位不存在")

    def test_aggregator_count_mismatch_is_rejected(self):
        text = (semantic_project()
                + semantic_component("结果工厂", {"创建的组件": "检测结果综合-5;"})
                + semantic_component("检测结果综合-5", {"输入槽位个数": "2"},
                                     semantic_component("检测结果接收槽位0")))
        self.assert_issue(mvp.recalc_verify_len(text), "实际接收槽位=1")

    def test_aggregator_without_saved_slots_is_warn_not_failure(self):
        text = (semantic_project()
                + semantic_component("结果工厂", {"创建的组件": "检测结果综合-5;"})
                + semantic_component("检测结果综合-5", {"输入槽位个数": "2"}))
        ok, messages = projectops.validate_text(mvp.recalc_verify_len(text), strict=True)
        self.assertTrue(ok, messages)
        self.assertTrue(any(m.startswith("WARN ") and "输入槽位个数" in m for m in messages))

    def test_child_factory_property_does_not_turn_parent_into_factory(self):
        text = semantic_project()
        parent = mvp.block(text, "相机-1")
        slot = mvp.child_block(parent, "图像发送槽")
        updated = slot.replace("</Component>",
                               '<创建的组件 type="1"><Val>不存在-9;</Val></创建的组件></Component>')
        text = mvp.recalc_verify_len(text.replace(parent, parent.replace(slot, updated)))
        ok, messages = projectops.validate_text(text, strict=True)
        self.assertTrue(ok, messages)

    def test_direct_children_do_not_include_grandchildren(self):
        text = semantic_component("parent", children=semantic_component(
            "child", children=semantic_component("grandchild")))
        self.assertEqual([n for n, _ in projectops.child_blocks(text)], ["child"])

    def test_strict_does_not_continue_after_malformed_structure(self):
        text = '<VerifyFileLen>0000000000000000</VerifyFileLen></Component><Component name="x">'
        text = text.replace("0000000000000000", "%016d" % projectops.verify_len_of(text))
        with patch.object(projectops, "_registration_messages") as semantic:
            self.assertFalse(projectops.validate_text(text, strict=True)[0])
        semantic.assert_not_called()

    def test_validate_file_forwards_strict_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.xml"
            path.write_bytes(project_text().encode("utf-8"))
            self.assertTrue(projectops.validate_file(path)[0])
            self.assertFalse(projectops.validate_file(path, strict=True)[0])


class ProtectedWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "fixture.xml"
        self.original = project_text()
        self.path.write_bytes(self.original.encode("utf-8"))
        self.updated = project_text("新值")
        for target, value in (("ROOT", self.root), ("BACKUP_DIR", self.root / "backups")):
            patcher = patch.object(paths, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(projectops.guard, "holder_names", return_value=[])
        self.holders = patcher.start()
        self.addCleanup(patcher.stop)
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_preview_leaves_bytes_and_backups_unchanged(self):
        self.assertEqual(projectops.protected_write(self.path, self.updated, [], False), 0)
        self.assertEqual(self.path.read_bytes(), self.original.encode("utf-8"))
        self.assertFalse(paths.BACKUP_DIR.exists())

    def test_preview_allowed_with_holder(self):
        self.holders.return_value = ["MVPlatform"]
        self.assertEqual(projectops.protected_write(self.path, self.updated, [], False), 0)
        self.assertEqual(self.path.read_bytes(), self.original.encode("utf-8"))

    def test_apply_refuses_holder_without_writing(self):
        self.holders.return_value = ["MVP_QApp"]
        with self.assertRaises(SystemExit) as error:
            projectops.protected_write(self.path, self.updated, [], True)
        self.assertEqual(error.exception.code, 3)
        self.assertEqual(self.path.read_bytes(), self.original.encode("utf-8"))
        self.assertFalse(paths.BACKUP_DIR.exists())

    def test_apply_backs_up_original_and_writes_valid_bytes(self):
        self.assertEqual(projectops.protected_write(self.path, self.updated, [], True), 0)
        backups = list(paths.BACKUP_DIR.rglob("fixture.xml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original.encode("utf-8"))
        self.assertEqual(self.path.read_bytes(), self.updated.encode("utf-8"))
        self.assertTrue(projectops.validate_file(self.path)[0])
        self.assertEqual(len(list(paths.BACKUP_DIR.rglob("manifest.json"))), 1)

    def test_drift_after_backup_must_not_be_overwritten(self):
        real_backup = projectops.guard.backup
        concurrent = project_text("外部最新修改").encode("utf-8")

        def backup_then_drift(*args, **kwargs):
            result = real_backup(*args, **kwargs)
            self.path.write_bytes(concurrent)
            return result

        with patch.object(projectops.guard, "backup", side_effect=backup_then_drift):
            try:
                projectops.protected_write(self.path, self.updated, [], True)
            except SystemExit:
                pass
        self.assertEqual(self.path.read_bytes(), concurrent)

    def test_drift_between_baseline_check_and_backup_must_not_be_overwritten(self):
        # 复现“第 1 步比较基线之后、第 2 步备份之前”的外部修改窗口
        real_backup = projectops.guard.backup
        concurrent = project_text("外部最新修改").encode("utf-8")

        def drift_then_backup(*args, **kwargs):
            self.path.write_bytes(concurrent)
            return real_backup(*args, **kwargs)

        with patch.object(projectops.guard, "backup", side_effect=drift_then_backup):
            with self.assertRaises(SystemExit):
                projectops.protected_write(self.path, self.updated, [], True,
                                           baseline=self.original)
        self.assertEqual(self.path.read_bytes(), concurrent)

    def test_same_second_writes_keep_distinct_backups(self):
        first, second, third = project_text("A"), project_text("B"), project_text("C")
        self.path.write_bytes(first.encode("utf-8"))
        with patch.object(projectops, "datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 1, 0, 0, 0)
            self.assertEqual(projectops.protected_write(
                self.path, second, [], True, baseline=first), 0)
            self.assertEqual(projectops.protected_write(
                self.path, third, [], True, baseline=second), 0)
        backups = sorted(p.read_bytes() for p in paths.BACKUP_DIR.rglob("fixture.xml"))
        self.assertEqual(len(backups), 2)
        self.assertEqual(set(backups), {first.encode("utf-8"), second.encode("utf-8")})


if __name__ == "__main__":
    unittest.main()
