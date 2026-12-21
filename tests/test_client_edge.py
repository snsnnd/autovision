"""Smoke & contract tests for the AutoVision IPC Edge Companion client."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from client import desktop_preferences
from client.bridge import IPCBridgeState, start_bridge_server
from client.desktop_app import launch_desktop_app, resolve_dist_dir
from vision_cli.envelope import CommandResult


class EdgeClientSmokeTests(unittest.TestCase):
    def test_instances_with_same_project_keep_independent_state_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VISION_STATE_DIR": tmp, "VISION_BIN_DIR": str(Path(tmp) / "main"),
        }):
            root = IPCBridgeState(resolve_dist_dir(), desktop_shell=True, locked_project="Demo")
            second = Path(tmp) / "second"
            (second / "Project").mkdir(parents=True)
            (second / "MVPlatform.exe").touch()
            (second / "Project/Demo.xml").touch()
            with patch.object(IPCBridgeState, "start_watch_monitor"):
                item = root.add_instance(str(second), "B", "")
                with self.assertRaisesRegex(ValueError, "已添加"):
                    root.add_instance(str(second / "."), "duplicate", "")
            reopened = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
            child = reopened.instances[item["id"]]
            self.assertEqual(child.locked_project, "Demo")
            self.assertNotEqual(child.daemon_port, reopened.daemon_port)
            self.assertNotEqual(child.runtime_cfg().state_dir, reopened.runtime_cfg().state_dir)
            self.assertEqual(child.runtime_cfg().bin_dir, second.resolve())
            child.bind_project("")
            self.assertEqual(reopened.locked_project, "Demo")
            from vision_cli import machine_instances
            rows = machine_instances.list_instances(reopened.runtime_cfg())
            self.assertEqual([r["id"] for r in rows], ["main", item["id"]])
            self.assertEqual(rows[1]["state_dir"], str(child.runtime_cfg().state_dir))

    def test_host_live_reader_skips_incompatible_bridge_without_error(self):
        from types import SimpleNamespace
        from vision_cli.config import RuntimeConfig
        from vision_cli.domains.host import HostLiveReader
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RuntimeConfig.load(bin_dir=root / "bin", project_dir=root / "Project", state_dir=root / "state")
            with patch("vision_cli.win_ui.target_paths", return_value=(root / "MVPlatform.exe", None)), \
                    patch("vision_cli.win_ui.running_processes", return_value=[SimpleNamespace(pid=42)]), \
                    patch("vision_cli.host_client.listening_endpoints_for_exe", return_value=[{"pid": 42, "port": 18066}]), \
                    patch("vision_cli.native_client.find_native_bridge", return_value=root / "mvp_bridge.exe"), \
                    patch("vision_cli.native_client.native_bridge_compatibility", return_value={"compatible": False}), \
                    patch("vision_cli.native_session.NativeSession") as factory:
                snap = HostLiveReader(cfg).snapshot()
            self.assertTrue(snap["running"])
            self.assertIsNone(snap["transport"])
            self.assertNotIn("native_probe_error", snap)
            factory.assert_not_called()

    def test_image_degrades_softly_when_webapi_lacks_image_and_bridge_incompatible(self):
        from client.bridge import _live_image
        from vision_cli import edge_monitor as em
        from vision_cli.errors import RuntimeFailure
        with patch.object(em, "monitor_base", return_value="http://localhost:8090/"), \
                patch.object(em.hc, "get_attributes", return_value={em.PROJECT: "Demo.xml"}), \
                patch.object(em.hc, "get_image", side_effect=RuntimeFailure("404")), \
                patch.object(em.hc.nc, "native_bridge_compatibility", return_value={"compatible": False}):
            self.assertEqual(_live_image(None, "Demo", "检测器.输出图像"),
                             {"src": "", "message": "当前 WebApi 未返回图像"})

    def test_image_uses_same_project_native_fallback_only_for_read(self):
        from client.bridge import _live_image
        from types import SimpleNamespace
        from vision_cli import edge_monitor as em
        from vision_cli.errors import RuntimeFailure
        with patch.object(em, "monitor_base", side_effect=["http://localhost:8090/", "native://127.0.0.1:18066"]), \
                patch.object(em.hc, "get_attributes", return_value={em.PROJECT: "Demo.xml"}), \
                patch.object(em.hc, "get_image", side_effect=[RuntimeFailure("404"), SimpleNamespace(raw_bytes=b"jpeg")]):
            self.assertTrue(_live_image(None, "Demo", "检测器.输出图像")["src"].startswith("data:image/jpeg"))
        with patch.object(em, "monitor_base", return_value="http://localhost:8090/"), \
                patch.object(em.hc, "get_attributes", return_value={em.PROJECT: "Other"}), \
                patch.object(em.hc, "get_image") as get:
            with self.assertRaisesRegex(ValueError, "不匹配"):
                _live_image(None, "Demo", "检测器.输出图像")
            get.assert_not_called()

    def test_ca_script_error_on_stdout_reaches_settings(self) -> None:
        state = IPCBridgeState(resolve_dist_dir())
        failed = subprocess.CompletedProcess([], 1, "[ssh-bootstrap] ERROR: This script must run from an elevated PowerShell session (Run as Administrator).", "")
        with patch("client.bridge.sys.platform", "win32"), patch("client.bridge.shutil.which", return_value="powershell.exe"), \
                patch("client.bridge.subprocess.run", return_value=failed):
            result = state.configure_ssh_ca(ca_public_key="ssh-ed25519 test", dry_run=True)
        self.assertFalse(result["ok"])
        self.assertIn("管理员权限", result["error"])

    def test_background_runner_without_project_honors_tray_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VISION_STATE_DIR": tmp, "VISION_BIN_DIR": str(Path(tmp) / "empty")
        }), patch("vision_cli.hub_runner.run_loop") as run:
            state = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
            state.hub_server_override = "https://hub.example"
            state.runner_token_override = "test-only"
            state.runner_autostart = True
            state.save_persisted_settings()
            server, reopened, _ = start_bridge_server(resolve_dist_dir(), desktop_shell=True)
            try:
                reopened.runner_thread.join(3)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0].project_dir, Path(tmp) / "empty" / "Project")
                self.assertFalse((Path(tmp) / "empty").exists())
                reopened.stop_runner()
                self.assertFalse(IPCBridgeState(resolve_dist_dir(), desktop_shell=True).runner_autostart)
            finally:
                server.shutdown()
                server.server_close()

    def test_waveform_latest_window_and_failed_read(self) -> None:
        state = IPCBridgeState(resolve_dist_dir())
        state.locked_project = "test"
        with patch("client.bridge.buffer_dom.buffer_list") as read:
            read.return_value = CommandResult({"records": [{"cycle_ms": 8}, {"cycle_ms": 7}]})
            self.assertEqual([p["value"] for p in state.waveform_series(2)["points"]], [7, 8])
            self.assertFalse(read.call_args.kwargs["oldest"])
            read.return_value = CommandResult({}, returncode=1, error="read failed")
            with self.assertRaisesRegex(RuntimeError, "read failed"):
                state.waveform_series()

    def test_runner_failure_visible_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"VISION_STATE_DIR": tmp}):
            state = IPCBridgeState(resolve_dist_dir())
            state.hub_server_override = "http://localhost"
            state.runner_token_override = "secret-token"
            with patch("vision_cli.hub_runner.run_loop", side_effect=RuntimeError("expired secret-token")):
                state.start_runner()
                state.runner_thread.join(3)
            status = state.locked_context()
            self.assertFalse(status["runner_running"])
            self.assertIn("expired", status["runner_error"])
            self.assertNotIn("secret-token", str(status))

    def test_desktop_preferences_survive_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VISION_STATE_DIR": tmp,
        }):
            server, state, port = start_bridge_server(resolve_dist_dir(), desktop_shell=True)
            snapshots = str(Path(tmp) / "snapshots")
            url = f"http://127.0.0.1:{port}/api/ipc/settings"
            prefs = {"render_mode": "software", "release_seconds": 5, "wave_fps": 30, "login_start": False}

            def save(**changes):
                request = urllib.request.Request(url + "/save", headers={"Content-Type": "application/json"},
                    data=json.dumps({"state_dir": snapshots, "desktop": {**prefs, **changes}}).encode())
                with urllib.request.urlopen(request, timeout=5) as response:
                    return json.load(response)

            try:
                with self.assertRaises(urllib.error.HTTPError) as invalid:
                    save(release_seconds=-1)
                self.assertEqual(invalid.exception.code, 400)
                path = Path(tmp) / "edge_desktop.json"
                self.assertFalse(path.exists())
                self.assertEqual(save()["data"]["context"]["desktop"], prefs)
                reopened = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
                self.assertTrue(reopened.is_initialized())
                self.assertEqual(reopened.state_dir, snapshots)
                with urllib.request.urlopen(url, timeout=5) as response:
                    self.assertEqual(json.load(response)["data"]["desktop"], prefs)
            finally:
                server.shutdown()
                server.server_close()

    def test_login_task_xml_decoding_and_matching(self) -> None:
        xml = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<Task><Principals><Principal><RunLevel>HighestAvailable</RunLevel></Principal></Principals>'
            '<Actions><Exec><Command>C:\\edge\\vision-client.exe</Command>'
            '<Arguments>--background</Arguments></Exec></Actions></Task>'
        )
        ascii_bytes = xml.encode("utf-8")
        utf16_bytes = b"\xff\xfe" + xml.encode("utf-16-le")
        self.assertEqual(desktop_preferences._decode_task_xml(ascii_bytes), xml)
        self.assertEqual(desktop_preferences._decode_task_xml(utf16_bytes), xml)
        completed = subprocess.CompletedProcess([], 0, ascii_bytes, b"")
        with patch("client.desktop_preferences.subprocess.run", return_value=completed), \
                patch("client.desktop_preferences.sys.executable", r"C:\edge\vision-bridge.exe"):
            self.assertTrue(desktop_preferences._login_task_matches("unused"))
        bad = subprocess.CompletedProcess([], 0, ascii_bytes.replace(b"HighestAvailable", b"Limited"), b"")
        with patch("client.desktop_preferences.subprocess.run", return_value=bad), \
                patch("client.desktop_preferences.sys.executable", r"C:\edge\vision-bridge.exe"):
            self.assertFalse(desktop_preferences._login_task_matches("unused"))

    def test_disable_login_start_reconciles_stale_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fake_login_start(enabled=None):
                calls.append(enabled)
                return False

            with patch("client.desktop_preferences.preferences_path", return_value=Path(tmp) / "edge_desktop.json"), \
                    patch("client.desktop_preferences._login_start", side_effect=fake_login_start):
                desktop_preferences.save({"render_mode": "auto", "release_seconds": 30,
                                          "wave_fps": 60, "login_start": False})
            self.assertEqual(calls, [False])
            saved = json.loads((Path(tmp) / "edge_desktop.json").read_text(encoding="utf-8"))
            self.assertNotIn("login_start", saved)

    def test_background_sentinel_auto_scans_and_detects_external_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "Project"
            (project_dir / "Demo").mkdir(parents=True)
            xml = project_dir / "Demo.xml"
            xml.write_text('<Component name="组件管理器" type="2"></Component>\n', encoding="utf-8")
            script = project_dir / "Demo" / "u1.c"
            script.write_text("int x = 1;\n", encoding="utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            env = {
                "VISION_STATE_DIR": str(state_dir),
                "VISION_BIN_DIR": str(root / "bin"),
                "VISION_PROJECT_DIR": str(project_dir),
                "AUTOVISION_IPC_PROJECT": "Demo",
            }
            with patch.dict(os.environ, env):
                seed = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
                seed.locked_project = "Demo"
                seed.save_persisted_settings()
                server, state, port = start_bridge_server(
                    resolve_dist_dir(), desktop_shell=True, watch_interval=0.05
                )
                try:
                    status_url = f"http://127.0.0.1:{port}/api/ipc/watch/status?limit=10"
                    data = {}
                    deadline = time.time() + 5
                    while time.time() < deadline:
                        with urllib.request.urlopen(status_url, timeout=3) as response:
                            data = json.load(response)["data"]
                        auto = data.get("auto_watch") or {}
                        if data.get("initialized") and auto.get("scan_count", 0) >= 1:
                            break
                        time.sleep(0.05)
                    self.assertTrue(data.get("initialized"), data)
                    self.assertTrue((data.get("auto_watch") or {}).get("running"), data)

                    xml.write_text('<Component name="组件管理器" type="2"><X>1</X></Component>\n',
                                   encoding="utf-8")
                    deadline = time.time() + 5
                    while time.time() < deadline:
                        with urllib.request.urlopen(status_url, timeout=3) as response:
                            data = json.load(response)["data"]
                        # The journal commits before the worker publishes its scan summary.
                        if data.get("recent_events") and data["auto_watch"].get("last_event_at"):
                            break
                        time.sleep(0.05)
                    self.assertTrue(data.get("recent_events"), data)
                    self.assertEqual(data["recent_events"][0]["changed_files"], ["Demo.xml"])
                    auto = data["auto_watch"]
                    self.assertTrue(auto.get("last_event_at"))
                    self.assertEqual(auto.get("last_changed_files"), ["Demo.xml"])
                    history_url = f"http://127.0.0.1:{port}/api/ipc/history?limit=10"
                    with urllib.request.urlopen(history_url, timeout=3) as response:
                        events = json.load(response)["data"]["events"]
                    self.assertTrue(any(ev.get("op") == "external.change" for ev in events))
                finally:
                    state.stop_watch_monitor()
                    server.shutdown()
                    server.server_close()

    def test_activation_with_autostart_starts_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "VISION_STATE_DIR": tmp,
            "VISION_BIN_DIR": str(Path(tmp) / "bin"),
            "VISION_PROJECT_DIR": str(Path(tmp) / "Project"),
        }):
            state = IPCBridgeState(resolve_dist_dir(), desktop_shell=True)
            activated = {
                "access_token": "hub_runner_test",
                "id": "runner-1",
                "name": "test_my",
                "platform": "windows-x64",
                "status": "ready",
            }
            with patch("client.bridge.HubClient") as hub_cls, \
                    patch.object(state, "start_runner", return_value={"running": True}) as start:
                hub_cls.return_value.activate_runner.return_value = activated
                result = state.activate_runner(
                    hub_server="http://hub.example",
                    activation_code="hub_activate_test",
                    runner_autostart=True,
                )
            self.assertTrue(result["runner_restarted"])
            self.assertTrue(result["runner_autostart"])
            self.assertEqual(state.runner_token_override, "hub_runner_test")
            self.assertEqual(state.line_name, "test_my")
            start.assert_called_once()

    def test_host_live_reader_reuses_one_native_connection_and_verifies(self) -> None:
        from types import SimpleNamespace
        from vision_cli.config import RuntimeConfig
        from vision_cli.domains.host import HostLiveReader

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "Project"
            project_dir.mkdir()
            (project_dir / "Demo.xml").write_text("<Component/>\n", encoding="utf-8")
            cfg = RuntimeConfig.load(bin_dir=root / "bin", project_dir=project_dir, state_dir=root / "state")
            fake = SimpleNamespace(opened=0, closed=False, calls=[])
            fake.open = lambda: (setattr(fake, "opened", fake.opened + 1) or {})
            fake.close = lambda: setattr(fake, "closed", True)

            def request(op, **kwargs):
                fake.calls.append((op, kwargs))
                if op == "get":
                    return {"data": {"values": {
                        "组件管理器.当前工程名称": "Demo",
                        "组件管理器.工作状态": "2",
                    }}}
                if op == "tree":
                    return {"data": {"components": ["虚拟相机设备-1", "图像检测器-3"]}}
                raise AssertionError(op)

            fake.request = request
            with patch("vision_cli.win_ui.target_paths", return_value=(root / "MVPlatform.exe", None)), \
                    patch("vision_cli.win_ui.running_processes", return_value=[SimpleNamespace(pid=42)]), \
                    patch("vision_cli.host_client.listening_endpoints_for_exe", return_value=[{"pid": 42, "port": 18066}]), \
                    patch("vision_cli.native_client.find_native_bridge", return_value=root / "mvp_bridge.exe"), \
                    patch("vision_cli.native_session.NativeSession", return_value=fake) as factory:
                reader = HostLiveReader(cfg)
                first = reader.snapshot()
                second = reader.snapshot()
                self.assertEqual(first["transport"], "native_18066")
                self.assertEqual(second["project"], "Demo")
                self.assertEqual(second["components_count"], 2)
                self.assertEqual(factory.call_count, 1)
                self.assertEqual(fake.opened, 1)
                verify = reader.verify("Demo")
                self.assertTrue(verify["ok"], verify)
                self.assertEqual(verify["data"]["transport"], "native_18066")
                reader.close()
                self.assertTrue(fake.closed)

    def test_frontend_bundle_is_present(self) -> None:
        dist = resolve_dist_dir()
        self.assertTrue((dist / "index.html").is_file(), f"missing bundle: {dist}")

    def test_no_hardcoded_demo_arrays_in_frontend_source(self) -> None:
        src_root = ROOT / "client" / "web" / "src"
        for tsx in src_root.rglob("*.tsx"):
            text = tsx.read_text(encoding="utf-8")
            self.assertNotIn("DEMO_", text, f"Found hardcoded demo data in {tsx}")
            self.assertNotIn("12,480", text, f"Found hardcoded KPI in {tsx}")

    def test_headless_check_reports_ready(self) -> None:
        self.assertEqual(launch_desktop_app(headless_check=True), 0)

    def test_bridge_serves_index_and_zero_ops_guard(self) -> None:
        server, _state, port = start_bridge_server(
            dist_dir=resolve_dist_dir(), port=0
        )
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/", timeout=10) as resp:
                body = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertIn(b"root", body.lower())

            with urllib.request.urlopen(f"{base}/api/ipc/waveform", timeout=10) as resp:
                wf = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(wf["ok"])
                self.assertIsInstance(wf["data"]["points"], list)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/hub/projects", timeout=10)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_settings_local_save_and_persistence(self) -> None:
        server, state, port = start_bridge_server(
            dist_dir=resolve_dist_dir(), port=0
        )
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory() as tmp:
            state.state_dir = tmp
            try:
                bad_req = urllib.request.Request(
                    f"{base}/api/ipc/settings/save",
                    data=json.dumps({"line_name": "hack"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                bad_req.add_header("Origin", "https://external.invalid")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=10)
                self.assertEqual(ctx.exception.code, 403)

                good_req = urllib.request.Request(
                    f"{base}/api/ipc/settings/save",
                    data=json.dumps({
                        "line_name": "测试产线-A1",
                        "locked_project": "TestProj",
                        "state_dir": tmp,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(good_req, timeout=10) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["data"]["context"]["line_name"], "测试产线-A1")
                    self.assertNotIn("pin_hash", json.loads((Path(tmp) / "ipc_client.json").read_text(encoding="utf-8")))
            finally:
                server.shutdown()
                server.server_close()

    def test_cli_parse_does_not_load_client(self) -> None:
        code = (
            "import sys; sys.path.insert(0, '.'); "
            "import vision_cli.cli as c; c.build_parser(); "
            "assert 'client.desktop_app' not in sys.modules, 'client eager-imported'"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_bootstrap_status_and_preview(self) -> None:
        server, _state, port = start_bridge_server(
            dist_dir=resolve_dist_dir(), port=0
        )
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/ipc/bootstrap/status", timeout=10) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertTrue(st["data"]["install_script_exists"])
                self.assertTrue(st["data"]["ssh_script_exists"])
                self.assertTrue(st["data"]["ssh_ca"]["script_exists"])

            req = urllib.request.Request(
                f"{base}/api/ipc/bootstrap/run",
                data=json.dumps({"apply": False, "install_ssh_server": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res["ok"])
                self.assertIn("-Preview", res["data"]["command"])
                self.assertIn("-InstallSshServer", res["data"]["command"])
        finally:
            server.shutdown()
            server.server_close()

    def test_first_run_onboarding_and_replay_guard(self) -> None:
        server, state, port = start_bridge_server(
            dist_dir=resolve_dist_dir(), port=0
        )
        base = f"http://127.0.0.1:{port}"
        with tempfile.TemporaryDirectory() as tmp:
            state.state_dir = tmp
            try:
                req1 = urllib.request.Request(
                    f"{base}/api/ipc/onboarding/complete",
                    data=json.dumps({
                        "line_name": "新装机-AOI-05",
                        "locked_project": "AOI_Line5",
                        "state_dir": tmp,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req1, timeout=10) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertFalse(res["data"]["context"]["first_run"])

                req2 = urllib.request.Request(
                    f"{base}/api/ipc/onboarding/complete",
                    data=json.dumps({"line_name": "tamper"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req2, timeout=10)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                server.shutdown()
                server.server_close()

if __name__ == "__main__":
    unittest.main()
