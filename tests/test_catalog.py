import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import catalog, cli, paths, projectops


def prop(name, value):
    return '<%s type="1"><Val>%s</Val><UILevel>0</UILevel></%s>' % (name, value, name)


def component(name, body=""):
    return '<Component name="%s" type="2">%s</Component>' % (name, body)


class CatalogContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        self.bin = self.root / "bin_win64"
        (self.bin / "Com_dll").mkdir(parents=True)
        for lib in ("BasePackage", "PowerCV"):
            (self.bin / "Com_dll" / (lib + ".dll")).write_bytes(b"dll")
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(paths, "PROJECT_DIR", self.projects))
        self.stack.enter_context(patch.object(paths, "BIN", self.bin))
        manager = component("组件管理器", prop("已使用的库文件", "BasePackage;PowerCV;"))
        factory = component("图像检测器", prop("创建的组件", "图像检测器-2;"))
        instance = component("图像检测器-2", prop("用户注释", "检测器"))
        system = component("槽位连接线", prop("创建的组件", "槽位连接线-3;"))
        line = component("槽位连接线-3")
        used = component("历史别名-9")
        text = projectops.mvp.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n' +
            manager + factory + instance + system + line + used)
        (self.projects / "sample.xml").write_text(text, encoding="utf-8")

    def json_list(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(catalog.list_cat(True, *args), 0)
        return json.loads(out.getvalue())

    def test_default_json_is_installable_compact_directory(self):
        data = self.json_list()
        self.assertEqual(data["mode"], "installable")
        names = {row["name"] for row in data["components"]}
        self.assertIn("图像检测器", names)
        self.assertNotIn("组件管理器", names)
        self.assertNotIn("槽位连接线", names)
        self.assertNotIn("历史别名", names)
        row = next(x for x in data["components"] if x["name"] == "图像检测器")
        self.assertEqual(row["template"], {
            "project": "sample", "instance": "图像检测器-2",
            "libs": ["BasePackage", "PowerCV"]})
        self.assertEqual(row["missing_libs"], [])
        self.assertNotIn("projects", row)
        self.assertNotIn("instances", row)
        self.assertNotIn("attributes", row)

    def test_detail_json_preserves_audit_fields(self):
        data = self.json_list(None, True)
        self.assertEqual(data["mode"], "detail")
        row = next(x for x in data["components"] if x["name"] == "图像检测器")
        self.assertIn("projects", row)
        self.assertIn("instances", row)
        self.assertIn("attributes", row)
        self.assertEqual(row["templates"][0]["instance"], "图像检测器-2")

    def test_missing_library_is_explicit_in_compact_output(self):
        self.projects.joinpath("sample.xml").write_text(
            self.projects.joinpath("sample.xml").read_text(encoding="utf-8").replace("PowerCV;", "Missing;")
            .replace("BasePackage;PowerCV;", "BasePackage;Missing;"), encoding="utf-8")
        data = self.json_list()
        row = next(x for x in data["components"] if x["name"] == "图像检测器")
        self.assertEqual(row["status"], "missing-library")
        self.assertEqual(row["missing_libs"], ["Missing"])

    def test_runtime_requires_instance_when_history_is_ambiguous(self):
        cat = catalog.scan()
        cat["图像检测器"]["instances"].update({"图像检测器-8"})
        with patch.object(catalog, "scan", return_value=cat):
            with self.assertRaisesRegex(SystemExit, "--instance"):
                catalog.show_cat("图像检测器", runtime=True)

    def test_runtime_accepts_explicit_instance(self):
        cat = catalog.scan()
        with patch.object(catalog, "scan", return_value=cat), \
             patch("mvpcli.attrops.component_info_data", return_value={
                 "用户注释": {"value": "运行时值", "type": 6, "range": ""},
             }) as info:
            self.assertEqual(catalog.show_cat("图像检测器", runtime=True,
                                              instance="图像检测器-2", as_json=True), 0)
        info.assert_called_once_with(None, "图像检测器-2")

    def test_runtime_explicit_instance_selects_dynamic_version_values(self):
        cat = catalog.scan()
        cat["图像检测器"]["instances"].add("图像检测器-8")
        output = io.StringIO()
        with patch.object(catalog, "scan", return_value=cat), \
             patch("mvpcli.attrops.component_info_data", return_value={
                 "版本属性": {"value": "v8", "type": 1, "range": "0-8"},
             }) as info, contextlib.redirect_stdout(output):
            self.assertEqual(catalog.show_cat("图像检测器", runtime=True,
                                              instance="图像检测器-8", as_json=True), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["runtime"]["instance"], "图像检测器-8")
        self.assertEqual(payload["runtime"]["attributes"]["版本属性"]["value"], "v8")
        info.assert_called_once_with(None, "图像检测器-8")

    def test_live_catalog_reads_current_instances_and_attributes(self):
        output = io.StringIO()
        with patch("mvpcli.attrops.component_names_data",
                   return_value=("http://127.0.0.1:8090/mvp/", ["图像检测器-2", "WebApi服务-1"])), \
             patch("mvpcli.attrops.component_info_data", side_effect=[
                 {"版本属性": {"value": "v2", "type": 1, "range": "0-2"}},
                 {"端口号": {"value": "8090", "type": 1, "range": ""}},
             ]) as info, contextlib.redirect_stdout(output):
            self.assertEqual(catalog.live(as_json=True, limit=1), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["source"],
                         "WebApi get-components-list + get-component-info")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["total"], 2)
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["components"][0]["type"], "图像检测器")
        info.assert_called_once_with("http://127.0.0.1:8090/mvp/", "图像检测器-2")

    def test_cli_exposes_detail_and_runtime_instance(self):
        with patch.object(catalog, "list_cat", return_value=0) as listed:
            self.assertEqual(cli.main(["mvp", "cat", "list", "--detail", "--json"]), 0)
        listed.assert_called_once_with(True, None, True)
        with patch.object(catalog, "show_cat", return_value=0) as shown:
            self.assertEqual(cli.main(["mvp", "cat", "show", "图像检测器",
                                       "--runtime", "--instance", "图像检测器-2"]), 0)
        shown.assert_called_once_with("图像检测器", False, True, "图像检测器-2")
        with patch.object(catalog, "live", return_value=0) as live:
            self.assertEqual(cli.main(["mvp", "cat", "live", "--json", "--limit", "2"]), 0)
        live.assert_called_once_with(True, None, 2)


if __name__ == "__main__":
    unittest.main()
