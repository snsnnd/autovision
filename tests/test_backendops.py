import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from mvpcli import backendops, cli


class BackendInventoryTests(unittest.TestCase):
    def _manifest(self):
        return {
            "schema_version": "test-1",
            "analysis_date": "2026-11-27",
            "runtime_execution_verified": False,
            "text_encoding": {"native_char_boundary": "GBK"},
            "native_abi": {"platform": "Windows x64", "calling_convention": "MSVC C++"},
            "primary_native_sdk": [
                {"name": "MVP_GetComponentTree", "declaration": "MSG_HEAD *MVP_GetComponentTree();",
                 "evidence_level": "export"},
                {"name": "MVP_UnknownFuture", "declaration": "void MVP_UnknownFuture();"},
            ],
            "cpp_user_interface": [{"name": "GetComponentTree"}],
            "component_subcommands": [
                {"id": 101, "name": "MVP_SETMEMATTR", "evidence_level": "header"},
                {"id": 999, "name": "FUTURE_COMMAND", "evidence_level": "unknown"},
            ],
            "wire_command_ids": [1],
            "host_script_functions": [],
            "qapp_optional_c_exports": [],
            "qapp_optional_inprocess_slots": [],
            "runtime_discovery": {"component_attributes": "MVP_GetComponentAttrInfo"},
            "completeness_limits": ["runtime not verified"],
        }

    def _file(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "manifest.json"
        path.write_text(json.dumps(self._manifest()), encoding="utf-8")
        return path

    def test_inventory_preserves_runtime_warning_and_classifies_unknowns(self):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = backendops.inventory(as_json=True, file=str(self._file()))
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["runtime_execution_verified"])
        self.assertEqual(payload["coverage"]["primary_native_sdk"]["partial"], 1)
        self.assertEqual(payload["coverage"]["primary_native_sdk"]["unknown"], 1)
        self.assertEqual(payload["coverage"]["component_subcommands"]["not_exposed"], 1)
        self.assertEqual(payload["coverage"]["component_subcommands"]["unknown"], 1)
        self.assertEqual(payload["runtime_discovery"]["component_attributes"],
                         "MVP_GetComponentAttrInfo")

    def test_commands_gaps_filters_only_complete_coverage(self):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = backendops.commands(as_json=True, file=str(self._file()), only_gaps=True)
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["count"], 2)
        self.assertEqual({row["id"] for row in payload["commands"]}, {101, 999})

    def test_gaps_separates_native_and_component_interfaces(self):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = backendops.gaps(as_json=True, file=str(self._file()))
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(len(payload["native_sdk_gaps"]), 2)
        self.assertEqual(len(payload["component_command_gaps"]), 2)
        self.assertFalse(payload["runtime_execution_verified"])

    def test_cli_registers_backend_subcommands(self):
        parser = cli.build_parser()
        for command in (
            ["mvp", "backend", "inventory"],
            ["mvp", "backend", "commands", "--gaps"],
            ["mvp", "backend", "gaps", "--json"],
            ["mvp", "backend", "probe", "--dll", "MVP_BaseLib.dll"],
            ["mvp", "backend", "native", "local-flag"],
            ["mvp", "backend", "native", "initial", "--local", "--call"],
        ):
            with self.subTest(command=command):
                self.assertTrue(callable(parser.parse_args(command).handler))

    def test_static_probe_does_not_load_or_call_and_reports_missing_dll(self):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = backendops.probe(as_json=True, file=str(self._file()), dll="missing.dll")
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["load_performed"])
        self.assertFalse(payload["call_performed"])
        self.assertEqual(payload["libraries"][0]["status"], "missing")

        with TemporaryDirectory() as temp:
            path = Path(temp) / "bad.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(SystemExit):
                backendops.inventory(file=str(path))


if __name__ == "__main__":
    unittest.main()
