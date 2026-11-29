import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli_anything.mvp.core import backend


class BackendTests(unittest.TestCase):
    def test_resolve_root_uses_explicit_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mvpcli").mkdir()
            (root / "mvpcli" / "__main__.py").write_text("", encoding="utf-8")
            (root / "mvpcli" / "cli.py").write_text("", encoding="utf-8")
            self.assertEqual(backend.resolve_root(root), root.resolve())

    def test_envelope_parses_json_and_keeps_diagnostics_separate(self):
        payload = backend._envelope(
            ["project", "list", "--json"], 0, '{"count": 2}\n', "", Path("C:/VisionCLI"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"], {"count": 2})
        self.assertEqual(payload["stdout"], "")

    def test_envelope_preserves_non_json_output(self):
        payload = backend._envelope(["about"], 1, "提示\n", "错误\n", Path("C:/VisionCLI"))
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["result"])
        self.assertEqual(payload["stdout"], "提示\n")
        self.assertEqual(payload["stderr"], "错误\n")

    def test_readonly_rejects_mutation(self):
        with self.assertRaises(backend.VisionCLIError):
            backend.run_readonly(["project", "new", "demo", "--apply"])

    def test_readonly_rejects_apply_even_for_known_prefix(self):
        with self.assertRaises(backend.VisionCLIError):
            backend.run_readonly(["project", "validate", "demo", "--apply"])

    @patch("cli_anything.mvp.core.backend.resolve_root")
    @patch("cli_anything.mvp.core.backend.subprocess.run")
    def test_run_forces_json_and_utf8(self, run_proc, resolve):
        root = Path("C:/VisionCLI")
        resolve.return_value = root
        run_proc.return_value.returncode = 0
        run_proc.return_value.stdout = '{"ok": true}'
        run_proc.return_value.stderr = ""
        result = backend.run(["status"], root=root)
        self.assertTrue(result["ok"])
        argv = run_proc.call_args.args[0]
        self.assertEqual(argv[-1], "--json")
        self.assertEqual(run_proc.call_args.kwargs["cwd"], str(root))
        self.assertEqual(run_proc.call_args.kwargs["text"], False)
        self.assertEqual(run_proc.call_args.kwargs["env"]["PYTHONIOENCODING"], "utf-8")

    @patch("cli_anything.mvp.core.backend.resolve_root")
    @patch("cli_anything.mvp.core.backend.subprocess.run")
    def test_run_can_preserve_normal_text_output(self, run_proc, resolve):
        root = Path("C:/VisionCLI")
        resolve.return_value = root
        run_proc.return_value.returncode = 0
        run_proc.return_value.stdout = "已创建工程\\n"
        run_proc.return_value.stderr = ""
        result = backend.run(["project", "new", "demo", "--apply"], root=root,
                             json_output=False)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["result"])
        self.assertEqual(result["stdout"], "已创建工程\\n")
        argv = run_proc.call_args.args[0]
        self.assertNotIn("--json", argv)
        self.assertEqual(result["command"][-1], "--apply")

    @patch("cli_anything.mvp.core.backend.run")
    def test_run_apply_adds_apply_without_json(self, run_command):
        run_command.return_value = {"ok": True, "command": []}
        backend.run_apply(["project", "new", "demo"])
        run_command.assert_called_once_with(
            ["project", "new", "demo", "--apply"],
            root=None,
            timeout=120.0,
            json_output=False,
        )

        raw = "组件管理器".encode("gbk")
        self.assertEqual(backend._decode_output(raw), "组件管理器")

    @patch("cli_anything.mvp.core.backend.resolve_root")
    @patch("cli_anything.mvp.core.backend.subprocess.run")
    def test_timeout_is_runtime_failure(self, run_proc, resolve):
        root = Path("C:/VisionCLI")
        resolve.return_value = root
        import subprocess
        run_proc.side_effect = subprocess.TimeoutExpired(["python"], 1, output="partial")
        result = backend.run(["status"], root=root, timeout=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["returncode"], 5)
        self.assertIn("超时", result["stderr"])


if __name__ == "__main__":
    unittest.main()
