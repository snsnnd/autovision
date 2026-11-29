import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli_anything.mvp.core import backend, plan


class PlanTests(unittest.TestCase):
    def valid(self, operations=None):
        return {
            "version": 1,
            "project": "demo",
            "operations": operations or [
                {"op": "project.new", "name": "demo", "blank": True},
                {"op": "component.add", "project": "demo", "type": "图像检测器",
                 "from_project": "test"},
                {"op": "project.validate", "project": "demo"},
            ],
        }

    def test_valid_plan(self):
        result = plan.validate(self.valid())
        self.assertTrue(result["ok"])
        self.assertEqual(result["operation_count"], 3)
        self.assertEqual(result["errors"], [])

    def test_version_is_required(self):
        data = self.valid()
        data["version"] = 2
        result = plan.validate(data)
        self.assertFalse(result["ok"])
        self.assertTrue(any("version" in x for x in result["errors"]))

    def test_component_source_is_explicit_and_mutually_exclusive(self):
        data = self.valid([{"op": "component.add", "project": "demo",
                            "type": "图像检测器", "from": "a", "from_project": "b"}])
        result = plan.validate(data)
        self.assertFalse(result["ok"])
        self.assertTrue(any("不能同时" in x for x in result["errors"]))

    def test_project_mismatch_is_rejected(self):
        data = self.valid([{"op": "project.resources", "project": "other"}])
        result = plan.validate(data)
        self.assertFalse(result["ok"])
        self.assertTrue(any("顶层 project" in x for x in result["errors"]))

    def test_unsafe_project_path_is_rejected(self):
        data = self.valid()
        data["project"] = "../outside"
        result = plan.validate(data)
        self.assertFalse(result["ok"])
        self.assertTrue(any("不安全路径" in x for x in result["errors"]))

    def test_project_new_requires_blank_or_source(self):
        data = self.valid([{"op": "project.new", "name": "demo"}])
        result = plan.validate(data)
        self.assertFalse(result["ok"])
        self.assertTrue(any("blank=true 或 from" in x for x in result["errors"]))

    def test_compile_mutating_operation_never_contains_apply(self):
        args, mutating = plan.compile_operation(
            {"op": "component.add", "project": "demo", "type": "图像检测器",
             "from_project": "test"}, "demo")
        self.assertTrue(mutating)
        self.assertNotIn("--apply", args)
        self.assertEqual(args[-1], "test")

    @patch("cli_anything.mvp.core.plan.backend.run_readonly")
    def test_preview_does_not_execute_mutations(self, run_readonly):
        run_readonly.return_value = {"ok": True, "returncode": 0, "command": [],
                                     "result": {"ok": True}, "stdout": "", "stderr": ""}
        result = plan.preview(self.valid([
            {"op": "project.new", "name": "demo", "blank": True},
            {"op": "component.add", "project": "demo", "type": "图像检测器",
             "from_project": "test"},
        ]))
        self.assertTrue(result["ok"])
        self.assertEqual(run_readonly.call_count, 0)
        self.assertTrue(all(x["status"] == "preview-only" for x in result["operations"]))
        self.assertTrue(all("--apply" in x["command"] for x in result["operations"]))

    @patch("cli_anything.mvp.core.plan.backend.run_readonly")
    def test_preview_executes_only_readonly_checks(self, run_readonly):
        run_readonly.return_value = {"ok": True, "returncode": 0,
                                     "command": ["mvpcli", "project", "validate", "demo"],
                                     "result": {"ok": True}, "stdout": "", "stderr": ""}
        result = plan.preview(self.valid([{"op": "project.validate", "project": "demo"}]))
        self.assertTrue(result["ok"])
        run_readonly.assert_called_once_with(["project", "validate", "demo", "--strict"], root=None)
        self.assertTrue(result["operations"][0]["executed"])

    def test_compile_runtime_check_flag(self):
        args, mutating = plan.compile_operation(
            {"op": "component.add", "project": "demo", "type": "图像检测器",
             "from_project": "test", "runtime_check": True}, "demo")
        self.assertTrue(mutating)
        self.assertIn("--runtime-check", args)

    def test_compile_auto_tools_flag(self):
        args, mutating = plan.compile_operation(
            {"op": "component.add", "project": "demo", "type": "图像检测器",
             "from_project": "test", "auto_tools": True}, "demo")
        self.assertTrue(mutating)
        self.assertIn("--auto-tools", args)

    @patch("cli_anything.mvp.core.plan.backend.run_apply")
    def test_apply_requires_explicit_confirmation(self, run_apply):
        result = plan.apply(self.valid([{"op": "component.add", "project": "demo",
                                        "type": "图像检测器", "from_project": "test"}]))
        self.assertFalse(result["ok"])
        self.assertIn("显式确认", result["error"])
        run_apply.assert_not_called()

    @patch("cli_anything.mvp.core.plan.backend.run_readonly")
    @patch("cli_anything.mvp.core.plan.backend.run_apply")
    def test_apply_executes_allowlisted_mutations_and_readonly_checks(self, run_apply,
                                                                       run_readonly):
        result_payload = {"ok": True, "returncode": 0, "command": [],
                          "result": {"ok": True}, "stdout": "", "stderr": ""}
        run_apply.return_value = result_payload
        run_readonly.return_value = result_payload
        result = plan.apply(self.valid(), confirm=True)
        self.assertTrue(result["ok"])
        self.assertEqual([x["status"] for x in result["operations"]],
                         ["applied", "applied", "checked"])
        self.assertEqual(run_apply.call_count, 2)
        self.assertEqual(run_readonly.call_count, 1)

    def test_read_and_validate_reads_utf8_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(self.valid(), ensure_ascii=False), encoding="utf-8")
            result = plan.read_and_validate(path)
            self.assertTrue(result["ok"])
            self.assertEqual(result["file"], str(path))


if __name__ == "__main__":
    unittest.main()
