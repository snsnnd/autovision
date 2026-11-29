import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from mvpcli import attrops, cfgio, mvpops, paths, procs


class RuntimeStartContracts(unittest.TestCase):
    def setUp(self):
        self.path = Path("gray.xml")
        self.output = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.output))
        self.discover = stack.enter_context(patch.object(
            attrops, "discover", return_value="http://127.0.0.1:8090/mvp/"))
        self.post = stack.enter_context(patch.object(attrops, "_post"))
        self.write = stack.enter_context(patch.object(attrops, "set_attrs", return_value=0))
        self.toolbar = stack.enter_context(patch.object(mvpops, "run_start", return_value=0))
        stack.enter_context(patch.object(mvpops.time, "sleep"))

    def response(self, state, name="gray.xml"):
        return 200, {"attrVals": [name, state]}, "application/json"

    def test_idle_project_is_started_and_running_state_is_confirmed(self):
        self.post.side_effect = [self.response("空闲状态"), self.response("正在运行")]
        self.assertEqual(mvpops._ensure_project_running(self.path), 0)
        self.write.assert_called_once_with(
            "http://127.0.0.1:8090/mvp/", ["组件管理器.启停开关=true"])
        self.toolbar.assert_not_called()
        self.assertEqual(self.post.call_count, 2)

    def test_already_running_does_not_toggle_or_click(self):
        self.post.return_value = self.response("正在运行")
        self.assertEqual(mvpops._ensure_project_running(self.path), 0)
        self.write.assert_not_called()
        self.toolbar.assert_not_called()

    def test_wrong_project_does_not_write_or_click(self):
        self.post.return_value = self.response("空闲状态", "old_gray.xml")
        self.assertEqual(mvpops._ensure_project_running(self.path), 5)
        self.write.assert_not_called()
        self.toolbar.assert_not_called()

    def test_idle_state_that_never_changes_is_failure(self):
        self.post.return_value = self.response("空闲状态")
        with patch.object(mvpops.time, "monotonic", side_effect=[0, 0, 9]):
            self.assertEqual(mvpops._ensure_project_running(self.path), 5)
        self.write.assert_called_once()
        self.toolbar.assert_not_called()

    def test_unavailable_webapi_falls_back_to_verified_toolbar_path(self):
        self.discover.side_effect = SystemExit("offline")
        self.toolbar.return_value = 5
        self.assertEqual(mvpops._ensure_project_running(self.path), 5)
        self.toolbar.assert_called_once_with(None, None)
        self.write.assert_not_called()
        self.post.assert_not_called()

    def test_missing_identity_or_state_is_not_running(self):
        self.post.return_value = 200, {"attrVals": ["gray.xml"]}, "application/json"
        self.assertEqual(mvpops._ensure_project_running(self.path), 5)
        self.write.assert_not_called()
        self.toolbar.assert_not_called()

    def test_read_failure_after_discovery_does_not_toggle_blindly(self):
        self.post.side_effect = SystemExit("read failed")
        self.assertEqual(mvpops._ensure_project_running(self.path), 5)
        self.write.assert_not_called()
        self.toolbar.assert_not_called()

    def test_start_project_delegates_to_state_check_not_load_logs(self):
        class Process:
            pid = 42

        with patch.object(paths, "project_file", return_value=self.path), \
             patch.object(cfgio, "set_values"), \
             patch.object(procs, "running", side_effect=[[], [Process()]]), \
             patch.object(procs, "start", return_value=0), \
             patch.object(procs, "titles_of", return_value=["MVPlatform - gray.xml"]), \
             patch.object(procs, "bring_on_screen", return_value=None), \
             patch.object(mvpops, "_wait_window", side_effect=[None, 1]), \
             patch.object(mvpops, "open_project", return_value=0), \
             patch.object(mvpops, "_ensure_project_running", return_value=5) as running, \
             patch.object(mvpops, "_wait_run_markers") as logs, \
             patch.object(mvpops, "_auto_start_cameras") as cameras:
            self.assertEqual(mvpops.start_project("gray", run=True), 5)
        running.assert_called_once_with(self.path)
        logs.assert_not_called()
        cameras.assert_not_called()
    def test_run_open_missing_project_has_user_error(self):
        missing = "__visioncli_missing_project_for_test_9f4d2.xml"
        with self.assertRaises(SystemExit) as ctx:
            mvpops.run_open(missing, None, "打开")
        self.assertIn("工程不存在", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
