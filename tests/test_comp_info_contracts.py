# -*- coding: utf-8 -*-
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import mvpops, projectops


class ComponentInfoRuntimeContracts(unittest.TestCase):
    def test_runtime_json_adds_live_schema_without_replacing_static_slots(self):
        text = projectops.mvp.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            '<Component name="组件管理器" type="2">'
            '<工程界面的组件 type="1"><Val>图像检测器-1;</Val></工程界面的组件>'
            '</Component>'
            '<Component name="图像检测器-1" type="2">'
            '<用户注释 type="1"><Val>detector</Val></用户注释>'
            '<Component name="图像接收槽" type="2">'
            '<槽位属性 type="1"><Val>slot</Val></槽位属性>'
            '</Component>'
            '</Component>')
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(mvpops.paths, "project_file", return_value=Path(tmp) / "demo.xml"), \
                patch.object(mvpops, "read_text", return_value=text), \
                patch.object(mvpops.attrops, "discover", return_value="http://127.0.0.1:8090/mvp/"), \
                patch.object(mvpops.attrops, "component_info_data", return_value={
                    "用户注释": {"value": "runtime", "type": 6, "range": ""},
                    "新属性": {"value": "1", "type": 1, "range": "0-9"},
                }), \
                contextlib.redirect_stdout(output):
            self.assertEqual(mvpops.comp_info("demo", "图像检测器-1", True, True), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["slots"][0]["name"], "图像接收槽")
        self.assertIn("新属性", payload["runtime"]["attributes"])
        self.assertEqual(payload["runtime"]["source"], "WebApi get-component-info")


if __name__ == "__main__":
    unittest.main()
