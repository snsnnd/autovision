# -*- coding: utf-8 -*-
import contextlib
import ctypes
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mvpcli import cli
from mvpcli import elevate


class StartJsonContracts(unittest.TestCase):
    def _args(self, **updates):
        values = {
            "json": True,
            "app": "mvp",
            "project": "sample",
            "run": False,
            "dry_run": True,
        }
        values.update(updates)
        return SimpleNamespace(**values)

    def test_start_json_wraps_human_output(self):
        output = io.StringIO()
        with patch.object(cli, "_do_start_text", return_value=0) as impl, \
                contextlib.redirect_stdout(output):
            self.assertEqual(cli._do_start(self._args()), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["returncode"], 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["project"], "sample")
        impl.assert_called_once()

    def test_start_json_converts_text_system_exit_to_failure(self):
        output = io.StringIO()
        with patch.object(cli, "_do_start_text", side_effect=SystemExit("工程不存在")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(cli._do_start(self._args()), 5)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 5)
        self.assertEqual(payload["error"], "工程不存在")
    def _relaunch_through_fake_uac(self, argv, returncode):
        captured = {}
        output = io.StringIO()
        expected = json.dumps({"ok": returncode == 0, "returncode": returncode}) + "\n"
        original_temp = tempfile.NamedTemporaryFile

        def parameters(values):
            self.assertEqual(values[:3], ["-X", "utf8", "-c"])
            captured["wrapper"] = values[3]
            return "PYTHON_WRAPPER_ARGUMENTS"

        def run_child(values, **kwargs):
            captured.update(child_argv=values, cwd=kwargs["cwd"], output_name=kwargs["stdout"].name)
            self.assertEqual(kwargs["stderr"], elevate.subprocess.STDOUT)
            kwargs["stdout"].write(expected.encode("utf-8"))
            return SimpleNamespace(returncode=returncode)

        def execute(ptr):
            info = ctypes.cast(ptr, ctypes.POINTER(elevate._SHELLEXECUTEINFOW)).contents
            self.assertEqual(info.lpFile, sys.executable)
            self.assertEqual(info.lpParameters, "PYTHON_WRAPPER_ARGUMENTS")
            self.assertEqual(info.lpDirectory, os.getcwd())
            info.hProcess = 64
            with patch.object(elevate.subprocess, "run", side_effect=run_child):
                with self.assertRaises(SystemExit) as exited:
                    exec(compile(captured["wrapper"], "<elevation-wrapper>", "exec"), {})
            self.assertEqual(exited.exception.code, returncode)
            return 1

        def exit_code(_handle, ptr):
            ctypes.cast(ptr, ctypes.POINTER(ctypes.wintypes.DWORD)).contents.value = returncode
            return 1

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(elevate.tempfile, "NamedTemporaryFile",
                             side_effect=lambda **kwargs: original_temp(dir=tmp, **kwargs)), \
                patch.object(elevate.subprocess, "list2cmdline", side_effect=parameters), \
                patch.object(ctypes.windll.shell32, "ShellExecuteExW", side_effect=execute), \
                patch.object(ctypes.windll.kernel32, "WaitForSingleObject", return_value=0), \
                patch.object(ctypes.windll.kernel32, "GetExitCodeProcess", side_effect=exit_code), \
                patch.object(ctypes.windll.kernel32, "CloseHandle", return_value=1), \
                contextlib.redirect_stdout(output):
            rc = elevate.relaunch(argv)
            self.assertFalse(Path(captured["output_name"]).exists())
        self.assertEqual(rc, returncode)
        self.assertEqual(output.getvalue(), expected)
        self.assertEqual(captured["child_argv"], [sys.executable, "-X", "utf8", "-m", "mvpcli", *argv])
        return captured

    def test_elevation_runs_python_without_cmd_redirection_and_preserves_json(self):
        self._relaunch_through_fake_uac(["mvp", "status", "--json"], 0)

    def test_elevation_preserves_shell_metacharacters_as_literal_arguments(self):
        self._relaunch_through_fake_uac(
            ["mvp", "attr", "set", '组件.属性=a&b|c>"d^e;中文 空格', "--json"], 0)

    def test_elevation_preserves_nonzero_child_exit_code(self):
        self._relaunch_through_fake_uac(["mvp", "snap", "组件", "--json"], 4)

    def test_elevated_output_preserves_utf8_chinese_in_text_capture(self):
        output = io.StringIO()
        with patch("locale.getpreferredencoding", return_value="gbk"), contextlib.redirect_stdout(output):
            elevate._write_relaunched_output("中文".encode("utf-8"))
        self.assertEqual(output.getvalue(), "中文")

    def test_elevated_output_supports_text_capture(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            elevate._write_relaunched_output(b'{"ok":true}\n')
        self.assertEqual(output.getvalue(), '{"ok":true}\n')


if __name__ == "__main__":
    unittest.main()
