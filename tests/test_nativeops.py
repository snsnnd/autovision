import contextlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mvpcli import nativeops


class NativeProbeTests(unittest.TestCase):
    def _file(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "manifest.json"
        path.write_text(json.dumps({
            "runtime_execution_verified": False,
            "primary_native_sdk": [{
                "name": "MVP_GetLocalFlag",
                "dll": "probe.dll",
                "export_matches": [{"name": "?MVP_GetLocalFlag@@YA_NXZ"}],
            }, {
                "name": "MVP_Initial",
                "dll": "probe.dll",
                "export_matches": [{"name": "initial"}],
            }, {
                "name": "MVP_Clear",
                "dll": "probe.dll",
                "export_matches": [{"name": "clear"}],
            }, {
                "name": "MVP_GetComponentTree",
                "dll": "probe.dll",
                "export_matches": [{"name": "tree"}],
            }, {
                "name": "MVP_SetAttributeVal",
                "dll": "probe.dll",
                "export_matches": [{"name": "setattr"}],
            }],
        }), encoding="utf-8")
        return path

    def test_requires_explicit_call_confirmation(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = nativeops.local_flag(as_json=True, file=str(self._file()))
        self.assertEqual(rc, 2)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["call_performed"])

    def test_initial_uses_clear_after_acceptance(self):
        output = io.StringIO()
        with patch.object(nativeops, "_target_dll", return_value=("probe.dll", Path("probe.dll"))), \
             patch.object(nativeops.backendops, "_pe_exports",
                          return_value={"initial", "clear"}), \
             patch.object(nativeops, "_run_initial_isolated",
                          return_value={"ok": True, "accepted": True, "cleared": True}) as run:
            with contextlib.redirect_stdout(output):
                rc = nativeops.initial(as_json=True, file=str(self._file()),
                                       call=True, local=True)
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["accepted"])
        self.assertTrue(payload["cleared"])
        run.assert_called_once_with(Path("probe.dll"), "initial", "clear", True, None, None, None, None, None, None, None)

    def test_initial_rejects_failed_initialization(self):
        output = io.StringIO()
        with patch.object(nativeops, "_target_dll", return_value=("probe.dll", Path("probe.dll"))), \
             patch.object(nativeops.backendops, "_pe_exports",
                          return_value={"initial", "clear"}), \
             patch.object(nativeops, "_run_initial_isolated",
                          return_value={"ok": True, "accepted": False, "cleared": False}):
            with contextlib.redirect_stdout(output):
                rc = nativeops.initial(as_json=True, file=str(self._file()),
                                       call=True, local=True)
        self.assertEqual(rc, 5)
        payload = json.loads(output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["accepted"])

    def test_initial_can_request_component_tree_copy(self):
        output = io.StringIO()
        tree = {"msg_len": 12, "msg_code": 1, "data_seg_num": 0,
                "i_val": 0, "sha256": "abc"}
        with patch.object(nativeops, "_target_dll", return_value=("probe.dll", Path("probe.dll"))), \
             patch.object(nativeops.backendops, "_pe_exports",
                          return_value={"initial", "clear", "tree"}), \
             patch.object(nativeops, "_run_initial_isolated",
                          return_value={"ok": True, "accepted": True, "cleared": True,
                                        "tree_checked": True, "tree": tree}) as run:
            with contextlib.redirect_stdout(output):
                rc = nativeops.initial(as_json=True, file=str(self._file()),
                                       call=True, local=True, check_tree=True)
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["component_tree_checked"])
        self.assertEqual(payload["component_tree"]["msg_len"], 12)
        run.assert_called_once_with(Path("probe.dll"), "initial", "clear", True, None, None, "tree", None, None, None, None)

    def test_initial_can_request_project_load_without_disk_write(self):
        output = io.StringIO()
        with patch.object(nativeops, "_target_dll", return_value=("probe.dll", Path("probe.dll"))), \
             patch.object(nativeops.backendops, "_pe_exports",
                          return_value={"initial", "clear", "setattr"}), \
             patch.object(nativeops, "_run_initial_isolated",
                          return_value={"ok": True, "accepted": True, "cleared": True,
                                        "project_set": True, "project": "copy.xml"}) as run:
            with contextlib.redirect_stdout(output):
                rc = nativeops.initial(as_json=True, file=str(self._file()),
                                       call=True, local=True, project="copy.xml")
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["project_set"])
        self.assertEqual(payload["project"], "copy.xml")
        self.assertFalse(payload["project_loaded"])
        run.assert_called_once_with(Path("probe.dll"), "initial", "clear", True,
                                    None, None, None, "setattr", "copy.xml", None, None)

    def test_calls_only_declared_bool_export_in_isolated_worker(self):
        output = io.StringIO()
        with patch.object(nativeops, "_target_dll", return_value=("probe.dll", Path("probe.dll"))), \
             patch.object(nativeops.backendops, "_pe_exports",
                          return_value={"?MVP_GetLocalFlag@@YA_NXZ"}), \
             patch.object(nativeops, "_run_isolated", return_value={"ok": True, "value": True}) as run:
            with contextlib.redirect_stdout(output):
                rc = nativeops.local_flag(as_json=True, file=str(self._file()), call=True)
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["call_performed"])
        self.assertTrue(payload["isolated_process"])
        self.assertTrue(payload["value"])
        self.assertFalse(payload["initialized"])
        self.assertFalse(payload["project_loaded"])
        run.assert_called_once_with(Path("probe.dll"), "?MVP_GetLocalFlag@@YA_NXZ")


if __name__ == "__main__":
    unittest.main()
