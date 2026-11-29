import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import paths, projectops, resourceops


def component(name, props=None, children=""):
    properties = "".join('<%s type="1"><Val>%s</Val></%s>' % (k, v, k)
                         for k, v in (props or {}).items())
    return '<Component name="%s" type="2">%s%s</Component>' % (name, properties, children)


class ResourceContracts(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.bin = self.root / "bin_win64"
        self.bin.mkdir()
        (self.bin / "Com_dll").mkdir()
        self.project = self.bin / "Project" / "sample.xml"
        self.project.parent.mkdir()
        self.attached = self.project.with_suffix("")
        self.attached.mkdir()
        self.stack.enter_context(patch.object(paths, "BIN", self.bin))
        self.stack.enter_context(patch.object(paths, "project_file", return_value=self.project))

    def write(self, body="", libraries=""):
        text = component("组件管理器", {"已使用的库文件": libraries,
                                     "图像存储根目录": "Z:/missing/output"}) + body
        self.project.write_bytes(text.encode("utf-8"))
        return resourceops.collect("sample")

    def camera(self, folder):
        return (component("虚拟相机设备", {"创建的组件": "自定义相机-7;",
                                         "图像文件夹路径": "Z:/factory-template-missing"})
                + component("自定义相机-7", {"图像文件夹路径": str(folder)}))

    def test_existing_registered_dll_passes_without_load_claim(self):
        (self.bin / "Com_dll" / "BasePackage.dll").write_bytes(b"not a real DLL")
        data = self.write(libraries="BasePackage;")
        self.assertTrue(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "ok")
        self.assertIn("未验证", data["entries"][0]["reason"])

    def test_missing_library_fails_and_json_has_nonzero_exit(self):
        self.write(libraries="Missing;")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(resourceops.check("sample", True), 4)
        data = json.loads(output.getvalue())
        self.assertFalse(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "required-missing")

    def test_configured_images_pass_without_reading_or_decoding_images(self):
        images = self.attached / "images"
        images.mkdir()
        (images / "sample.BMP").write_bytes(b"not a bitmap")
        data = self.write(self.camera(images))
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertIn("未验证解码", data["entries"][0]["reason"])

    def test_empty_image_directory_fails(self):
        images = self.attached / "images"
        images.mkdir()
        self.assertFalse(self.write(self.camera(images))["ok"])

    def test_missing_image_directory_fails(self):
        self.assertFalse(self.write(self.camera(self.attached / "missing"))["ok"])

    def test_relative_camera_directory_uses_runtime_cwd_not_cli_cwd(self):
        (self.bin / "images").mkdir()
        (self.bin / "images" / "one.bmp").write_bytes(b"bitmap")
        data = self.write(self.camera("images"))
        self.assertTrue(data["ok"])
        self.assertEqual(Path(data["entries"][0]["path"]), self.bin / "images")

    def test_factories_and_nested_slots_are_not_active_inputs(self):
        body = component("C语言脚本组件", {"创建的组件": "脚本-2;", "组件源代码文件": "missing.c"})
        (self.attached / "real.c").write_bytes(b"source")
        body += component("脚本-2", {"组件源代码文件": "real.c"},
                          component("接收槽", {"组件源代码文件": "not-an-instance.c"}))
        data = self.write(body)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertEqual(data["entries"][0]["component"], "脚本-2")

    def test_missing_output_directory_is_not_an_input_failure(self):
        data = self.write(component("图像检测器", {"创建的组件": "检测器-3;"})
                          + component("检测器-3", {"保存为图像文件": "Z:/absent/out.bmp"}))
        self.assertTrue(data["ok"])
        self.assertEqual(data["entries"], [])

    def test_description_and_rule_have_distinct_resolution_roots(self):
        (self.attached / "device.xml").write_bytes(b"description")
        (self.bin / "ConfigRulePCP.xml").write_bytes(b"rule")
        data = self.write(component("接口-8", {"组件描述文件": "device.xml",
                                               "配置规则描述文件": "ConfigRulePCP.xml"}))
        self.assertTrue(data["ok"])
        self.assertEqual({e["path"] for e in data["entries"]},
                         {str(self.attached / "device.xml"), str(self.bin / "ConfigRulePCP.xml")})

    def test_missing_script_does_not_search_other_projects_by_basename(self):
        unrelated = self.project.parent / "another"
        unrelated.mkdir()
        (unrelated / "same.c").write_bytes(b"unrelated")
        data = self.write(component("脚本-3", {"组件源代码文件": "same.c"}))
        self.assertFalse(data["ok"])

    def test_unknown_type_is_explicitly_uncovered(self):
        data = self.write(component("神秘算法", {"创建的组件": "算法-4;"}) + component("算法-4"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "unknown")
        self.assertEqual(data["entries"][0]["kind"], "coverage")

    def test_unknown_image_format_is_not_claimed_invalid_or_decodable(self):
        images = self.attached / "images"
        images.mkdir()
        (images / "special.raw").write_bytes(b"pixels")
        data = self.write(self.camera(images))
        self.assertTrue(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "unknown")

    def test_non_utf8_project_is_reported_without_replacement_decoding(self):
        self.project.write_bytes(component("组件管理器").encode("gbk"))
        data = resourceops.collect("sample")
        self.assertFalse(data["ok"])
        self.assertIn("UTF-8", data["entries"][0]["reason"])

    def test_checker_is_read_only_including_project_newlines(self):
        self.write(libraries="Missing;")
        before = self.project.read_bytes(), self.project.stat().st_mtime_ns
        resourceops.collect("sample")
        self.assertEqual(before, (self.project.read_bytes(), self.project.stat().st_mtime_ns))

    def test_missing_manager_is_failure(self):
        self.project.write_text(component("未知实例-1"), encoding="utf-8")
        self.assertFalse(resourceops.collect("sample")["ok"])

    def test_linked_path_is_unknown_not_a_missing_static_value(self):
        body = component("脚本-4", {"组件源代码文件": "missing.c"})
        body = body.replace("</组件源代码文件>", "<LinkAttr>设置-8.源码</LinkAttr></组件源代码文件>")
        data = self.write(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "unknown")

    def test_empty_file_reference_is_missing(self):
        data = self.write(component("脚本-4", {"组件源代码文件": ""}))
        self.assertFalse(data["ok"])
        self.assertEqual(data["entries"][0]["status"], "required-missing")


if __name__ == "__main__":
    unittest.main()
