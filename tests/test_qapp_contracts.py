import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from mvpcli import qappops


UI_TEXT = '''<?xml version="1.0" encoding="UTF-8"?>
<ui version="4.0">
 <class>Form</class>
 <widget class="QWidget" name="Form">
  <property name="windowTitle"><string notr="true">Fixture</string></property>
  <widget class="QLabel" name="label">
   <property name="text"><string>Original</string></property>
  </widget>
  <widget name="empty" native="true" class="QWidget"/>
 </widget>
 <resources/>
 <connections/>
</ui>
'''


class WidgetTextContracts(unittest.TestCase):
    def test_nested_and_self_closing_spans_preserve_document_order(self):
        spans = qappops._widget_spans(UI_TEXT)
        self.assertEqual(
            [(s["name"], s["class"], s["depth"]) for s in spans],
            [("Form", "QWidget", 0), ("label", "QLabel", 1),
             ("empty", "QWidget", 1)],
        )
        self.assertTrue(spans[2]["self_closing"])
        for span in spans:
            node = ET.fromstring(UI_TEXT[span["start"]:span["end"]])
            self.assertEqual(node.attrib["name"], span["name"])

    def test_direct_properties_exclude_child_properties(self):
        span = qappops._widget_spans(UI_TEXT)[0]
        props = qappops._block_props(UI_TEXT[span["start"]:span["end"]])
        self.assertEqual([name for name, _ in props], ["windowTitle"])

    def test_edit_parent_preserves_child_with_same_property(self):
        block = '''<widget class="QWidget" name="parent">
 <property name="toolTip"><string>Parent</string></property>
 <widget class="QLabel" name="child">
  <property name="toolTip"><string>Child</string></property>
 </widget>
</widget>'''
        changed = qappops._set_prop_in_block(
            block, "toolTip", "Changed", "string", "\n")
        root = ET.fromstring(changed)
        self.assertEqual(root.find("property/string").text, "Changed")
        self.assertEqual(root.find("widget/property/string").text, "Child")

    def test_adding_parent_property_does_not_replace_child_property(self):
        block = '''<widget class="QWidget" name="parent">
 <widget class="QLabel" name="child">
  <property name="toolTip"><string>Child</string></property>
 </widget>
</widget>'''
        changed = qappops._set_prop_in_block(
            block, "toolTip", "Parent", "string", "\n")
        root = ET.fromstring(changed)
        self.assertEqual(root.find("property/string").text, "Parent")
        self.assertEqual(root.find("widget/property/string").text, "Child")

    def test_string_values_round_trip_xml_characters(self):
        value = '测量 < 5 & 标记 > 2 "quoted"'
        block = '<widget class="QLabel" name="label"/>'
        changed = qappops._set_prop_in_block(
            block, "text", value, "string", "\n")
        self.assertEqual(ET.fromstring(changed).find("property/string").text, value)

    def test_replacing_property_preserves_notr(self):
        changed, _ = qappops._edit_one(
            UI_TEXT, "Form", [("windowTitle", "标题", "string")], "\n", "fixture.ui")
        node = ET.fromstring(changed).find("widget/property/string")
        self.assertEqual(node.text, "标题")
        self.assertEqual(node.attrib, {"notr": "true"})

    def test_invalid_rect_arity_is_rejected(self):
        with self.assertRaises(SystemExit):
            qappops._prop_xml("geometry", "1,2,3", "rect", " ", "\n")

    def test_batch_boolean_is_encoded_as_qt_boolean(self):
        name, changes = qappops._op_changes({"widget": "label", "enabled": False}, 0)
        self.assertEqual(name, "label")
        self.assertEqual(changes, [("enabled", "false", "bool")])

    def test_ui_name_rejects_absolute_and_traversal_paths(self):
        for value in ("../outside.ui", "..\\outside.ui", "C:\\outside.ui", "/tmp/outside.ui"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                qappops._ui_name(value)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "fixture.ui"
        self.raw = b"\xef\xbb\xbf" + UI_TEXT.replace("\n", "\r\n").encode("utf-8")
        self.path.write_bytes(self.raw)
        self.output = io.StringIO()
        for attr, kwargs in (
            ("_ui_file", {"return_value": self.path}),
            ("_assert_closed", {}),
            ("_backup_ui", {}),
        ):
            mocker = patch.object(qappops, attr, **kwargs)
            setattr(self, attr, mocker.start())
            self.addCleanup(mocker.stop)
        self.stdout_context = redirect_stdout(self.output)
        self.stdout_context.__enter__()
        self.addCleanup(self.stdout_context.__exit__, None, None, None)

    def edit(self, ops, apply=False):
        return qappops.ui_batch_edit(
            "fixture", "fixture", json.dumps(ops), apply, True)

    def test_preview_reports_change_without_writing_or_backing_up(self):
        self.assertEqual(self.edit([{"widget": "label", "text": "预览"}]), 0)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self._assert_closed.assert_not_called()
        self._backup_ui.assert_not_called()
        report = json.loads(self.output.getvalue())
        self.assertFalse(report["written"])
        self.assertEqual(report["changed"], 1)

    def test_invalid_later_widget_leaves_whole_batch_unwritten(self):
        with self.assertRaises(SystemExit):
            self.edit([{"widget": "label", "text": "Changed"},
                       {"widget": "missing", "text": "Invalid"}], apply=True)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self._assert_closed.assert_not_called()
        self._backup_ui.assert_not_called()

    def test_unknown_later_field_leaves_whole_batch_unwritten(self):
        with self.assertRaises(SystemExit):
            self.edit([{"widget": "label", "text": "Changed"},
                       {"widget": "empty", "notAField": 1}], apply=True)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self._backup_ui.assert_not_called()

    def test_apply_checks_holder_then_backup_before_writing(self):
        calls = Mock()
        calls.attach_mock(self._assert_closed, "closed")
        calls.attach_mock(self._backup_ui, "backup")
        self._backup_ui.side_effect = lambda p: self.assertEqual(p.read_bytes(), self.raw)
        self.assertEqual(self.edit([{"widget": "label", "text": "已改"}], apply=True), 0)
        self.assertEqual([call[0] for call in calls.mock_calls], ["closed", "backup"])
        self._backup_ui.assert_called_once_with(self.path)
        written = self.path.read_bytes()
        self.assertTrue(written.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\n", written.replace(b"\r\n", b""))
        root = ET.fromstring(written)
        self.assertEqual(root.find(".//widget[@name='label']/property/string").text, "已改")
        self.assertTrue(json.loads(self.output.getvalue())["written"])

    def test_holder_rejection_preserves_bytes_and_skips_backup(self):
        self._assert_closed.side_effect = SystemExit("holder is running")
        with self.assertRaises(SystemExit):
            self.edit([{"widget": "label", "text": "Blocked"}], apply=True)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self._backup_ui.assert_not_called()

    def test_backup_failure_prevents_write(self):
        self._backup_ui.side_effect = OSError("backup failed")
        with self.assertRaises(OSError):
            self.edit([{"widget": "label", "text": "Blocked"}], apply=True)
        self.assertEqual(self.path.read_bytes(), self.raw)


class ScriptContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "main.py"
        self.path.write_bytes(b'camera = "original"\n')
        self.output = io.StringIO()
        context = redirect_stdout(self.output)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        main_path = patch.object(qappops, "_main_py", return_value=self.path)
        main_path.start()
        self.addCleanup(main_path.stop)

    def test_set_var_preview_does_not_write(self):
        original = self.path.read_bytes()
        self.assertEqual(qappops.script_set_var("fixture", "camera", "新相机", False), 0)
        self.assertEqual(self.path.read_bytes(), original)

    def test_set_var_escapes_quotes_and_backslashes(self):
        value = 'D:\\设备\\"camera"'
        with patch.object(qappops, "_write_py", return_value=0) as writer:
            qappops.script_set_var("fixture", "camera", value, False)
        source = writer.call_args.args[1]
        import ast
        self.assertEqual(ast.literal_eval(ast.parse(source).body[0].value), value)

    def test_non_utf8_script_is_rejected_without_changes(self):
        raw = 'camera = "相机"\r\n'.encode("gbk")
        self.path.write_bytes(raw)
        with self.assertRaises(SystemExit):
            qappops.script_set_var("fixture", "camera", "new", False)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_invalid_python_is_rejected_even_in_preview(self):
        with self.assertRaises(SystemExit):
            qappops._write_py(self.path, "def broken(:\n", False, False, "fixture")
        self.assertEqual(self.path.read_bytes(), b'camera = "original"\n')

    def test_known_bug_set_var_must_reject_function_local_assignment(self):
        self.path.write_bytes(b'def setup():\n    camera = "local"\n')
        with self.assertRaises(SystemExit):
            qappops.script_set_var("fixture", "camera", "new", False)

    def test_known_bug_script_validation_must_reject_python35_fstrings(self):
        with self.assertRaises(SystemExit):
            qappops._write_py(self.path, 'camera = f"{1}"\n', False, False, "fixture")

    def test_target_syntax_rejects_35_unsupported_forms(self):
        for code in ('def f(a, /):\n    pass\n',
                     'value = 1_000\n',
                     'match 1:\n    case 1:\n        pass\n'):
            with self.subTest(code=code), self.assertRaises(SystemExit):
                qappops._write_py(self.path, code, False, False, "fixture")

    def test_script_check_uses_target_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp) / "fixture.xml"
            xml.write_text("<fixture/>", encoding="utf-8")
            project_dir = Path(tmp) / "fixture"
            project_dir.mkdir()
            (project_dir / "main.py").write_text('camera = f"{1}"\n', encoding="utf-8")
            with patch.object(qappops.paths, "project_file", return_value=xml):
                self.assertEqual(qappops.script_check("fixture", as_json=True), 4)


if __name__ == "__main__":
    unittest.main()
