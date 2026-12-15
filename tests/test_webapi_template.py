"""Built-in minimal ``WebApi服务`` template for clean runtimes without donor XML.

Covers:
- ``component_templates.webapi_template_text`` validates strict and carries
  the verified Chinese property shape / port / libs.
- ``catalog.find_webapi_template`` prefers a donor project but falls back to
  the built-in template when no donor exists.
- ``project new --with-webapi`` and ``ProjectDocument.ensure_webapi`` produce
  the same shape at the requested port.
- Preview (no ``--apply``) writes no project file.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from vision_cli import catalog, component_templates as ct, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import project as proj_dom


def _make_env(root: Path) -> RuntimeConfig:
    bin_dir = root / "bin"
    proj_dir = root / "projects"
    state_dir = root / "state"
    (bin_dir / "Com_dll").mkdir(parents=True, exist_ok=True)
    (bin_dir / "Project").mkdir(parents=True, exist_ok=True)
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)


def _instance_names(text: str) -> list[str]:
    return [name for name, _ in xs.top_components(text) if re.fullmatch(r"WebApi服务-\d+", name)]


class WebApiTemplateTests(unittest.TestCase):
    def test_webapi_template_text_validates_strict_and_sets_props(self) -> None:
        text = ct.webapi_template_text(port=8123)

        report = xs.validate_text(text, strict=True)
        self.assertTrue(report.ok, report.errors)

        comps = xs.top_component_map(text)
        self.assertIn("组件管理器", comps)
        self.assertIn(ct.WEBAPI_TYPE, comps)
        instances = _instance_names(text)
        self.assertEqual(instances, ["WebApi服务-1"])

        factory_own = xs.own_text(comps[ct.WEBAPI_TYPE])
        self.assertIn("MVP的WebApi接口", factory_own)
        self.assertEqual(xs.get_list(factory_own, "创建的组件"), instances)

        instance_own = xs.own_text(comps["WebApi服务-1"])
        self.assertEqual(xs.get_prop(instance_own, "服务端口号"), "8123")
        self.assertEqual(xs.get_prop(instance_own, "启动服务"), "true")
        self.assertEqual(xs.get_prop(instance_own, "数据文件目录"), "log/")
        self.assertEqual(xs.get_prop(instance_own, "ws发送字符串"), "test-测试")
        for prop in ("WS回环测试", "输出调试信息", "ws收发源于本地属性", "ws接收字符串"):
            self.assertIn(f"<{prop}", instance_own)

        libs = xs.get_list(comps["组件管理器"], "已使用的库文件")
        self.assertIn("WebApi", libs)
        self.assertIn("BasePackage", libs)
        self.assertIn("PowerCV", libs)

    def test_find_webapi_template_falls_back_on_clean_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            self.assertEqual(list(cfg.project_dir.glob("*.xml")), [])
            self.assertEqual(list((cfg.bin_dir / "Project").glob("*.xml")), [])

            text = catalog.find_webapi_template(cfg)
            self.assertIsInstance(text, str)
            self.assertIn('<Component name="WebApi服务"', text)
            self.assertTrue(xs.validate_text(text, strict=True).ok)

    def test_project_new_with_webapi_uses_builtin_on_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            res = proj_dom.project_new(cfg, "demo", with_webapi=True, port=8097, apply=True)
            self.assertEqual(res.returncode, 0)

            path = cfg.project_dir / "demo.xml"
            self.assertTrue(path.is_file())
            text = xs.read_text(path)
            self.assertTrue(xs.validate_text(text, strict=True).ok)

            comps = xs.top_component_map(text)
            instances = _instance_names(text)
            self.assertEqual(len(instances), 1)
            instance_name = instances[0]
            self.assertIn(instance_name, xs.get_list(comps[ct.WEBAPI_TYPE], "创建的组件"))
            self.assertEqual(xs.get_prop(xs.own_text(comps[instance_name]), "服务端口号"), "8097")
            self.assertEqual(xs.get_prop(xs.own_text(comps[instance_name]), "启动服务"), "true")
            self.assertIn("WebApi", xs.get_list(comps["组件管理器"], "已使用的库文件"))
            self.assertEqual(res.data["validation"]["ok"], True)

    def test_project_document_ensure_webapi_builtin_same_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            doc = xs.ProjectDocument.blank(cfg.resolve_project_file("ensured"))
            name = doc.ensure_webapi(ct.webapi_template_text(), port=8098)
            self.assertRegex(name, r"WebApi服务-\d+")
            outcome = doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)
            self.assertTrue(outcome["applied"])

            text = xs.read_text(cfg.project_dir / "ensured.xml")
            self.assertTrue(xs.validate_text(text, strict=True).ok)
            comps = xs.top_component_map(text)
            self.assertIn(name, comps)
            self.assertEqual(xs.get_prop(xs.own_text(comps[name]), "服务端口号"), "8098")
            self.assertEqual(xs.get_prop(xs.own_text(comps[name]), "启动服务"), "true")
            self.assertIn("WebApi", xs.get_list(comps["组件管理器"], "已使用的库文件"))
            self.assertIn(name, xs.get_list(comps[ct.WEBAPI_TYPE], "创建的组件"))

    def test_donor_project_takes_precedence_over_builtin(self) -> None:
        donor = (
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            + xs._BLANK_MANAGER
            + '<Component name="WebApi服务" type="2">'
            '<用户注释 type="1"><Val>DONOR_MARKER</Val></用户注释>'
            '<创建的组件 type="1"><Val>WebApi服务-1;</Val></创建的组件></Component>\r\n'
            + '<Component name="WebApi服务-1" type="2">'
            '<用户注释 type="1"><Val>DONOR_MARKER</Val></用户注释>'
            '<服务端口号 type="1"><Val>7777</Val></服务端口号>'
            '<启动服务 type="1"><Val>true</Val></启动服务></Component>\r\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            # 1) Active project dir donor wins over the built-in fallback.
            (cfg.project_dir / "webapi.xml").write_text(donor, encoding="utf-8")
            text = catalog.find_webapi_template(cfg)
            self.assertIn("DONOR_MARKER", text)
            self.assertIn("<Val>7777</Val>", text)
            self.assertNotIn("API探针：MVP WebApi HTTP服务", text)

            # 2) Read-only <bin_dir>/Project fallback donor is used when the
            #    active project dir has no donor.
            (cfg.project_dir / "webapi.xml").unlink()
            fallback = cfg.bin_dir / "Project" / "webapi.xml"
            fallback.write_text(donor, encoding="utf-8")
            text2 = catalog.find_webapi_template(cfg)
            self.assertIn("DONOR_MARKER", text2)
            self.assertIn("<Val>7777</Val>", text2)

    def test_preview_with_webapi_writes_no_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_env(Path(tmp))
            res = proj_dom.project_new(cfg, "preview", with_webapi=True, port=8099, apply=False)
            self.assertEqual(res.returncode, 0)
            self.assertFalse((cfg.project_dir / "preview.xml").exists())
            self.assertEqual(list(cfg.project_dir.glob("*.xml")), [])
            self.assertIs(res.data["applied"], False)
            self.assertEqual(res.data["effect_tier"], "previewed")
            self.assertTrue(res.data["validation"]["ok"])


if __name__ == "__main__":
    unittest.main()
