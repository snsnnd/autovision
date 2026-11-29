import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cli_anything.mvp import mvp_cli


class CliTests(unittest.TestCase):
    def setUp(self):
        self.ok = {"ok": True, "returncode": 0, "result": {"ready": True},
                   "stdout": "", "stderr": "", "command": [], "visioncli_root": ""}

    def test_help_is_available_without_host(self):
        with self.assertRaises(SystemExit) as raised:
            mvp_cli.main(["--help"])
        self.assertEqual(raised.exception.code, 0)

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_catalog_list_maps_to_mvp_catalog(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["catalog", "list", "--detail"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0], ["mvp", "cat", "list", "--detail"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_validate_keeps_strict_and_emits_envelope(self, run):
        run.return_value = self.ok
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = mvp_cli.main(["project", "validate", "demo", "--strict"])
        self.assertEqual(result, 0)
        self.assertIn('"ok": true', out.getvalue())
        self.assertEqual(run.call_args.args[0], ["project", "validate", "demo", "--strict"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_runtime_show_keeps_explicit_instance(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["catalog", "show", "图像检测器",
                               "--runtime", "--instance", "图像检测器-2"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0], ["mvp", "cat", "show", "图像检测器",
                                                  "--runtime", "--instance", "图像检测器-2"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_live_catalog_maps_url_and_limit(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["catalog", "live", "--url", "http://127.0.0.1:8090/mvp/",
                               "--limit", "3"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0], ["mvp", "cat", "live",
                                                  "--url", "http://127.0.0.1:8090/mvp/",
                                                  "--limit", "3"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_backend_probe_maps_as_read_only_command(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["backend", "probe", "--dll", "MVP_BaseLib.dll"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0],
                         ["mvp", "backend", "probe", "--dll", "MVP_BaseLib.dll"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_backend_native_requires_and_maps_explicit_call(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["backend", "native", "local-flag", "--call"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0],
                         ["mvp", "backend", "native", "local-flag", "--call"])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_backend_native_initial_maps_endpoint_and_followup_check(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["backend", "native", "initial", "--local", "--call",
                               "--check-local-flag", "--tree"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0], [
            "mvp", "backend", "native", "initial", "--call", "--local",
            "--check-local-flag", "--tree",
        ])

    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_host_verify_maps_project_and_empty_flag(self, run):
        run.return_value = self.ok
        result = mvp_cli.main(["host", "verify", "--project", "demo", "--allow-empty"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0],
                         ["mvp", "host", "verify", "--project", "demo", "--allow-empty"])

        run.return_value = self.ok
        result = mvp_cli.main(["project", "resources", "demo"])
        self.assertEqual(result, 0)
        self.assertEqual(run.call_args.args[0], ["mvp", "resources", "demo"])


    @patch("cli_anything.mvp.mvp_cli.backend.run_readonly")
    def test_failed_backend_returns_its_exit_code(self, run):
        failed = dict(self.ok, ok=False, returncode=4, stderr="校验失败")
        run.return_value = failed
        result = mvp_cli.main(["project", "resources", "demo"])
        self.assertEqual(result, 4)

    @patch("cli_anything.mvp.mvp_cli.plan.read_and_validate")
    def test_plan_validate_is_local_and_read_only(self, validate):
        validate.return_value = {"ok": True, "version": 1, "errors": [],
                                 "warnings": [], "operations": []}
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            result = mvp_cli.main(["plan", "validate", str(Path(tmp) / "plan.json")])
        self.assertEqual(result, 0)
        validate.assert_called_once()

    @patch("cli_anything.mvp.mvp_cli.plan.load")
    @patch("cli_anything.mvp.mvp_cli.plan.apply")
    def test_plan_apply_requires_and_passes_confirmation(self, apply, load):
        load.return_value = {"version": 1, "project": "demo", "operations": []}
        apply.return_value = {"ok": True, "mode": "apply", "operations": []}
        result = mvp_cli.main(["plan", "apply", "plan.json", "--confirm"])
        self.assertEqual(result, 0)
        apply.assert_called_once()
        self.assertTrue(apply.call_args.kwargs["confirm"])

    @patch("cli_anything.mvp.mvp_cli.plan.preview")
    @patch("cli_anything.mvp.mvp_cli.plan.load")
    def test_plan_preview_delegates_compiled_plan(self, load, preview):
        load.return_value = {"version": 1, "project": "demo", "operations": []}
        preview.return_value = {"ok": True, "mode": "preview", "operations": []}
        with contextlib.redirect_stdout(io.StringIO()):
            result = mvp_cli.main(["plan", "preview", "plan.json"])
        self.assertEqual(result, 0)
        preview.assert_called_once_with(load.return_value, root=None)


if __name__ == "__main__":
    unittest.main()
