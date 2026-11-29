# -*- coding: utf-8 -*-
import contextlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mvpcli import stateops


class HostVerifyContracts(unittest.TestCase):
    def test_verify_requires_real_component_tree_by_default(self):
        output = io.StringIO()
        responses = [
            (200, {"attrVals": ["sample.xml", "正在运行"]}, "application/json"),
            (200, {"compNames": ["组件管理器", "图像检测器-1"]}, "application/json"),
        ]
        with patch.object(stateops.procs, "running",
                          return_value=[SimpleNamespace(pid=42)]), \
                patch.object(stateops.attrops, "discover",
                             return_value="http://127.0.0.1:8090/mvp/"), \
                patch.object(stateops.attrops, "_post", side_effect=responses), \
                patch.object(stateops.paths, "project_file", return_value=Path("sample.xml")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(stateops.host_verify("sample", as_json=True), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["components"], ["组件管理器", "图像检测器-1"])

    def test_verify_fails_when_host_is_not_running(self):
        output = io.StringIO()
        with patch.object(stateops.procs, "running", return_value=[]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(stateops.host_verify(as_json=True), 1)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 1)


if __name__ == "__main__":
    unittest.main()
