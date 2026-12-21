from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import edge_restart as er
from vision_cli.domains import upgrade as upgrade_dom
from vision_cli.config import RuntimeConfig
from vision_cli.errors import RuntimeFailure


class EdgeRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "AutoVisionEdge"
        (self.root / "releases" / "8.0.0-1" / "vision-bridge").mkdir(parents=True)
        (self.root / "state" / "instances" / "child").mkdir(parents=True)
        (self.root / "current.txt").write_text("8.0.0-1", encoding="utf-8")
        (self.root / "AutoVisionEdge.exe").write_bytes(b"MZ")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_find_edge_root_climbs_from_nested_instance_state(self) -> None:
        self.assertEqual(er.find_edge_root(self.root / "state" / "instances" / "child"), self.root)

    def test_schedule_restart_builds_detached_helper_without_daemon_tree_kill(self) -> None:
        captured: dict = {}

        class FakeProc:
            pid = 4321

        def fake_popen(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return FakeProc()

        with (
            mock.patch.object(er, "_list_edge_processes", return_value=([100], [(200, 100), (201, 200)])),
            mock.patch.object(er.subprocess, "Popen", side_effect=fake_popen),
        ):
            result = er.schedule_edge_restart(self.root, delay_seconds=6.0)

        self.assertTrue(result["scheduled"])
        self.assertEqual(result["ui_pid"], 100)
        self.assertEqual(result["sidecar_pid"], 200)
        argv = captured["argv"]
        self.assertIn("powershell.exe", argv[0])
        encoded = argv[argv.index("-EncodedCommand") + 1]
        script = base64.b64decode(encoded).decode("utf-16le")
        self.assertIn("Start-Sleep -Milliseconds 6000", script)
        self.assertIn("Stop-Process -Id 100 -Force", script)
        self.assertIn("Get-Process -Id 200", script)
        self.assertIn("Stop-Process -Id 200 -Force", script)
        self.assertIn("Start-Process -FilePath", script)
        self.assertIn("AutoVisionEdge.exe", script)
        self.assertNotIn("201", script)
        self.assertFalse(captured["kwargs"]["close_fds"] is False)

    def test_restart_requires_running_desktop_client(self) -> None:
        with mock.patch.object(er, "_list_edge_processes", return_value=([], [])):
            with self.assertRaisesRegex(RuntimeFailure, "未找到正在运行的"):
                er.resolve_restart_targets(self.root)

    def test_edge_update_restart_option_schedules_after_apply(self) -> None:
        cfg = RuntimeConfig.load(state_dir=self.root / "state", bin_dir=self.root, project_dir=self.root)
        fake_update = {"applied": True, "root": str(self.root), "previous_version": "8.0.0-0",
                       "current_version": "8.0.0-1"}
        with (
            mock.patch("vision_cli.edge_update.apply_update", return_value=fake_update),
            mock.patch.object(er, "schedule_edge_restart", return_value={
                "scheduled": True, "delay_seconds": 6.0, "helper_pid": 99,
                "ui_pid": 100, "sidecar_pid": 200, "edge_root": str(self.root),
                "launcher": str(self.root / "AutoVisionEdge.exe"),
            }) as sched,
        ):
            res = upgrade_dom.edge_update(cfg, manifest="latest.json", apply=True, restart=True)
        self.assertTrue(res.data["restart_scheduled"])
        self.assertEqual(res.data["restart_delay_seconds"], 6.0)
        self.assertIn("重启", res.text)
        sched.assert_called_once()
        self.assertEqual(sched.call_args.kwargs["delay_seconds"], 6.0)


if __name__ == "__main__":
    unittest.main()
