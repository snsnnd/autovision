"""Isolated unit tests for vision_cli host elevation, login, open-project, cfg, and start/run flows."""

from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import cli, elevate, host_client as hc, win_ui, xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.errors import RuntimeFailure  # noqa: E402


def _make_fake_env(tmp: Path) -> tuple[RuntimeConfig, Path, Path]:
    bin_dir = tmp / "bin"
    proj_dir = bin_dir / "Project"
    log_dir = bin_dir / "log"
    state_dir = tmp / "state"
    com_dll_dir = bin_dir / "Com_dll"
    proj_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    com_dll_dir.mkdir(parents=True)
    # Blank projects declare these libraries; host start preflight requires them.
    for lib in ("BasePackage", "PowerCV", "TCCScript"):
        (com_dll_dir / f"{lib}.dll").write_bytes(b"MZ")
    exe = bin_dir / "MVPlatform.exe"
    exe.write_bytes(b"MZ")
    cfg_file = bin_dir / "MVPlatform.cfg"
    cfg_file.write_text(
        "<MainConfig>\n  <StartProject><Val></Val></StartProject>\n  <AutoRun><Val>false</Val></AutoRun>\n</MainConfig>\n",
        encoding="utf-8",
    )
    proj_file = proj_dir / "demo.xml"
    xs.ProjectDocument.blank(proj_file).commit(apply=True, backup_root=state_dir / "backups")
    cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=proj_dir, state_dir=state_dir)
    return cfg, exe, proj_file


class ElevateAndCliDispatchTests(unittest.TestCase):
    def test_winerror_740_triggers_uac_relaunch_and_preserves_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, proj = _make_fake_env(Path(tmp))
            err_740 = OSError("requires elevation")
            err_740.winerror = 740

            def fake_relaunch(argv, *, cwd=None, as_json=False):
                sys.stdout.write(json.dumps({
                    "ok": True,
                    "returncode": 0,
                    "operation": "host.start",
                    "phase": "ok",
                    "data": {"started": True, "pid": 4321},
                    "error": None,
                }, ensure_ascii=False) + "\n")
                return 0, "", b"{}"

            stdout = io.StringIO()
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.win_ui._popen_host", side_effect=err_740),
                mock.patch("vision_cli.elevate.relaunch", side_effect=fake_relaunch) as rel_mock,
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(stdout),
            ):
                os.environ.pop(elevate.NO_ELEVATE_ENV, None)
                os.environ.pop(elevate.ELEVATED_CHILD_ENV, None)
                rc = cli.main([
                    "host", "start", "--project", "demo",
                    "--bin-dir", str(cfg.bin_dir),
                    "--project-dir", str(cfg.project_dir),
                    "--state-dir", str(cfg.state_dir),
                    "--json",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(rel_mock.call_count, 1)
            payload = json.loads(stdout.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["pid"], 4321)

    def test_no_elevate_emits_structured_error_without_uac(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            err_740 = OSError("requires elevation")
            err_740.winerror = 740
            stdout = io.StringIO()
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.win_ui._popen_host", side_effect=err_740),
                mock.patch("vision_cli.elevate.relaunch") as rel_mock,
                contextlib.redirect_stdout(stdout),
            ):
                rc = cli.main([
                    "host", "start", "--project", "demo",
                    "--bin-dir", str(cfg.bin_dir),
                    "--project-dir", str(cfg.project_dir),
                    "--state-dir", str(cfg.state_dir),
                    "--no-elevate",
                    "--json",
                ])
            self.assertEqual(rc, 5)
            rel_mock.assert_not_called()
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["phase"], "runtime")
            self.assertIn("WinError 740", payload["error"])

    def test_uac_cancel_returns_1223_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            stdout = io.StringIO()
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.elevate.relaunch", return_value=(1223, "已取消 Windows UAC 管理员授权，命令未执行", b"")),
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(stdout),
            ):
                os.environ.pop(elevate.NO_ELEVATE_ENV, None)
                os.environ.pop(elevate.ELEVATED_CHILD_ENV, None)
                rc = cli.main([
                    "host", "login",
                    "--bin-dir", str(cfg.bin_dir),
                    "--project-dir", str(cfg.project_dir),
                    "--state-dir", str(cfg.state_dir),
                    "--elevate",
                    "--json",
                ])
            self.assertEqual(rc, 1223)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["phase"], "cancelled")
            self.assertTrue(payload["data"]["uac_cancelled"])

    def test_uipi_elevated_target_raises_elevation_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=999)
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.is_admin", return_value=False),
                mock.patch("vision_cli.win_ui.is_process_elevated", return_value=True),
            ):
                with self.assertRaises(elevate.ElevationRequiredError):
                    win_ui.login_host(cfg, timeout=1.0)
                with self.assertRaises(elevate.ElevationRequiredError):
                    win_ui.open_project(cfg, "demo", timeout=1.0)
                with self.assertRaises(elevate.ElevationRequiredError):
                    win_ui.stop_host(cfg, timeout=1.0)

    def test_daemon_auto_elevates_and_frozen_exe_launch_builds_cleanly(self) -> None:
        import base64
        from vision_cli import daemon as daemon_mod

        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            out_path = Path(tmp) / "elev.out"

            # 1. Frozen vcli.exe relaunch uses PowerShell -EncodedCommand directly on sys.executable
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", r"C:\Apps\vcli.exe"),
            ):
                exe_name, params = elevate._build_relaunch_launch(
                    ["daemon", "start", "--json", "--elevate"],
                    work_dir=tmp,
                    out_path=out_path,
                )
            self.assertEqual(exe_name, "powershell.exe")
            self.assertIn("-EncodedCommand ", params)
            enc_b64 = params.split("-EncodedCommand ", 1)[1]
            decoded_ps = base64.b64decode(enc_b64).decode("utf-16-le")
            self.assertIn("C:\\Apps\\vcli.exe", decoded_ps)
            self.assertIn("'daemon', 'start', '--json', '--no-elevate'", decoded_ps)
            self.assertNotIn("-m vision_cli", decoded_ps)

            # 2. Frozen start_daemon_background spawns [sys.executable, "--no-elevate", ...] without "-m vision_cli"
            seen_cmd: list[str] = []

            class _FakeProc:
                pid = 4242

                def poll(self):
                    return None

            def _fake_popen(cmd, **_kw):
                seen_cmd.extend(cmd)
                return _FakeProc()

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", r"C:\Apps\vcli.exe"),
                mock.patch("vision_cli.daemon.connect_running_daemon", side_effect=[None, ({"pid": 4242, "host": "127.0.0.1", "port": 5555}, {"is_admin": True})]),
                mock.patch("vision_cli.daemon.subprocess.Popen", side_effect=_fake_popen),
            ):
                res = daemon_mod.start_daemon_background(cfg, timeout=2.0)
            self.assertFalse(res["already_running"])
            self.assertEqual(seen_cmd[0], r"C:\Apps\vcli.exe")
            self.assertNotIn("-m", seen_cmd)
            self.assertIn("--no-elevate", seen_cmd)

            # 3. `daemon start` auto-triggers UAC relaunch when not admin and not yet running,
            #    skips UAC when already running or --no-elevate is passed
            def _ok_relaunch(argv, *, cwd=None, as_json=False):
                if as_json:
                    print(json.dumps({"ok": True, "returncode": 0, "operation": "daemon.start", "phase": "ok", "data": {"pid": 999}, "error": None}))
                return 0, "", b""

            stdout = io.StringIO()
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.daemon.connect_running_daemon", return_value=None),
                mock.patch("vision_cli.elevate.relaunch", side_effect=_ok_relaunch) as rel_mock,
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(stdout),
            ):
                os.environ.pop(elevate.NO_ELEVATE_ENV, None)
                os.environ.pop(elevate.ELEVATED_CHILD_ENV, None)
                rc = cli.main(["--state-dir", str(cfg.state_dir), "daemon", "start", "--json"])
            self.assertEqual(rc, 0)
            rel_mock.assert_called_once()

            # Already running -> no UAC prompt
            with (
                mock.patch.object(os, "name", "nt"),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.daemon.connect_running_daemon", return_value=({"pid": 1, "host": "127.0.0.1", "port": 5555}, {"uptime_s": 1, "rpc_count": 0, "collectors": [], "is_admin": True})),
                mock.patch("vision_cli.elevate.relaunch") as rel_skip,
                mock.patch.dict(os.environ, {}, clear=False),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                os.environ.pop(elevate.NO_ELEVATE_ENV, None)
                os.environ.pop(elevate.ELEVATED_CHILD_ENV, None)
                rc2 = cli.main(["--state-dir", str(cfg.state_dir), "daemon", "start", "--json"])
            self.assertEqual(rc2, 0)
            rel_skip.assert_not_called()


class LoginAndOpenDialogTests(unittest.TestCase):
    def test_loading_does_not_send_http_to_native_listener(self) -> None:
        with (
            mock.patch.object(win_ui, "running_processes", return_value=[SimpleNamespace(pid=42)]),
            mock.patch.object(win_ui, "top_windows", return_value=[]),
            mock.patch.object(hc, "listening_ports_for_exe", return_value=[18066, 8090]),
            mock.patch.object(hc, "get_attributes", return_value={"组件管理器.当前工程名称": "demo.xml"}) as get,
        ):
            result = win_ui._wait_project_loaded(Path("host.exe"), Path("demo.xml"), timeout=1)
        self.assertEqual(result["matched_by"], "webapi")
        get.assert_called_once_with(hc.base_of(8090), ["组件管理器.当前工程名称"])

    def test_login_clicks_confirm_button_ignoring_spaces_and_waits_for_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=1001)
            clicked: list[int] = []
            step = {"count": 0}

            def fake_top(pid: int):
                step["count"] += 1
                if step["count"] <= 2:
                    return [(111, "登录", "#32770", True)]
                return [(222, "MVPlatform", "Afx:00400000", True)]

            with (
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.is_admin", return_value=True),
                mock.patch("vision_cli.win_ui.top_windows", side_effect=fake_top),
                mock.patch("vision_cli.win_ui.child_windows", return_value=[(301, "确 定", "Button")]),
                mock.patch("vision_cli.win_ui.is_window_visible", return_value=True),
                mock.patch("vision_cli.win_ui.click_button", side_effect=lambda h: clicked.append(h) or True),
                mock.patch("time.sleep"),
            ):
                res = win_ui.login_host(cfg, timeout=3.0)
            self.assertTrue(res["logged_in"])
            self.assertFalse(res["already_logged_in"])
            self.assertEqual(clicked, [301])
            self.assertEqual(res["main_hwnd"], 222)

    def test_login_fails_fast_on_init_error_modal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=1001)
            step = {"count": 0}

            def fake_top(_pid: int):
                step["count"] += 1
                if step["count"] <= 2:
                    return [(111, "登录", "#32770", True)]
                return [(444, "MVPlatform", "#32770", True)]

            def fake_children(hwnd: int):
                if hwnd == 111:
                    return [(301, "确 定", "Button")]
                return [(401, "MVP初始化失败！", "Static"), (402, "确定", "Button")]

            with (
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.is_admin", return_value=True),
                mock.patch("vision_cli.win_ui.top_windows", side_effect=fake_top),
                mock.patch("vision_cli.win_ui.child_windows", side_effect=fake_children),
                mock.patch("vision_cli.win_ui.is_window_visible", return_value=True),
                mock.patch("vision_cli.win_ui.click_button", return_value=True),
                mock.patch("time.sleep"),
            ):
                with self.assertRaises(RuntimeFailure) as ctx:
                    win_ui.login_host(cfg, timeout=3.0)
            self.assertIn("MVP初始化失败", str(ctx.exception))

    def test_open_dialog_filters_hidden_cfiledialog_and_verifies_wm_gettext(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=2002)
            text_box: dict[int, str] = {}
            clicked: list[int] = []
            phase = {"state": "main"}

            def fake_top(_pid: int):
                if phase["state"] == "main":
                    return [(100, "MVPlatform", "AfxMain", True)]
                if phase["state"] == "dialog":
                    return [
                        (100, "MVPlatform", "AfxMain", True),
                        (200, "打开", "#32770", False),  # hidden CFileDialog template
                        (201, "提示", "#32770", True),   # non-open dialog (no Edit)
                        (202, "打开工程", "#32770", True),
                    ]
                return [(100, "MVPlatform - demo.xml", "AfxMain", True)]

            def fake_children(hwnd: int):
                if hwnd == 200:
                    return [(2001, "", "Edit")]
                if hwnd == 201:
                    return [(2011, "无关提示", "Static"), (2012, "确定", "Button")]
                if hwnd == 202:
                    return [
                        (2021, "", "Edit"),   # hidden Edit
                        (2022, "", "Edit"),   # visible IDC_EDIT_FILENAME (1045)
                        (2023, "确 定", "Button"),
                    ]
                return []

            visible_map = {100: True, 200: False, 2001: False, 201: True, 202: True, 2021: False, 2022: True, 2023: True}
            ctrl_ids = {2021: 999, 2022: win_ui.IDC_EDIT_FILENAME, 2023: win_ui.IDOK}

            def fake_send_cmd(hwnd: int, cmd_id: int) -> None:
                if hwnd == 100 and cmd_id == win_ui.ID_FILE_OPEN:
                    phase["state"] = "dialog"

            def fake_set_text(hwnd: int, value: str) -> bool:
                text_box[hwnd] = value
                return True

            def fake_get_text(hwnd: int) -> str:
                return text_box.get(hwnd, "")

            def fake_click(hwnd: int) -> bool:
                clicked.append(hwnd)
                if hwnd == 2023:
                    phase["state"] = "loaded"
                return True

            with (
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.is_admin", return_value=True),
                mock.patch("vision_cli.win_ui.top_windows", side_effect=fake_top),
                mock.patch("vision_cli.win_ui.child_windows", side_effect=fake_children),
                mock.patch("vision_cli.win_ui.is_window_visible", side_effect=lambda h: visible_map.get(h, False)),
                mock.patch("vision_cli.win_ui.ctrl_id", side_effect=lambda h: ctrl_ids.get(h, 0)),
                mock.patch("vision_cli.win_ui.dlg_item", return_value=None),
                mock.patch("vision_cli.win_ui.send_command", side_effect=fake_send_cmd),
                mock.patch("vision_cli.win_ui.set_window_text", side_effect=fake_set_text),
                mock.patch("vision_cli.win_ui.get_window_text", side_effect=fake_get_text),
                mock.patch("vision_cli.win_ui.click_button", side_effect=fake_click),
                mock.patch("vision_cli.host_client.listening_ports_for_exe", return_value=[]),
                mock.patch("time.sleep"),
            ):
                res = win_ui.open_project(cfg, "demo", timeout=5.0)
            self.assertTrue(res["opened"])
            self.assertEqual(res["dialog_hwnd"], 202)
            # Internal Project/demo.xml uses filename only, external uses full path
            self.assertEqual(res["dialog_text"], "demo.xml")
            self.assertEqual(text_box[2022], "demo.xml")
            self.assertEqual(clicked, [2023])

            ext = Path(tmp) / "outside" / "ext_proj.xml"
            self.assertEqual(win_ui._dialog_project_text(ext, cfg), str(ext))

    def test_open_project_readback_mismatch_refuses_to_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, proj = _make_fake_env(Path(tmp))
            clicked: list[int] = []
            with (
                mock.patch("vision_cli.win_ui.child_windows", return_value=[(301, "", "Edit"), (302, "确定", "Button")]),
                mock.patch("vision_cli.win_ui.is_window_visible", return_value=True),
                mock.patch("vision_cli.win_ui.ctrl_id", return_value=win_ui.IDC_EDIT_FILENAME),
                mock.patch("vision_cli.win_ui.dlg_item", return_value=None),
                mock.patch("vision_cli.win_ui.set_window_text", return_value=True),
                mock.patch("vision_cli.win_ui.get_window_text", return_value="wrong.xml"),
                mock.patch("vision_cli.win_ui.click_button", side_effect=lambda h: clicked.append(h) or True),
                mock.patch("time.sleep"),
            ):
                with self.assertRaises(RuntimeFailure) as ctx:
                    win_ui._set_dialog_edit_and_submit(999, proj, cfg=cfg)
            self.assertEqual(clicked, [])
            self.assertIn("校验失败", str(ctx.exception))

    def test_open_project_rejection_modal_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=3003)

            def fake_top(_pid: int):
                return [(100, "MVPlatform", "AfxMain", True), (500, "MVPlatform", "#32770", True)]

            def fake_children(hwnd: int):
                if hwnd == 500:
                    return [(501, "工程文件为空,无法打开", "Static"), (502, "确定", "Button")]
                return []

            with (
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.top_windows", side_effect=fake_top),
                mock.patch("vision_cli.win_ui.child_windows", side_effect=fake_children),
                mock.patch("vision_cli.win_ui.is_window_visible", return_value=True),
                mock.patch("vision_cli.win_ui.click_button", return_value=True) as btn_mock,
                mock.patch("vision_cli.host_client.listening_ports_for_exe", return_value=[]),
                mock.patch("time.sleep"),
            ):
                with self.assertRaises(RuntimeFailure) as ctx:
                    win_ui._wait_project_loaded(exe, proj, timeout=30.0)
            self.assertIn("工程文件为空", str(ctx.exception))
            btn_mock.assert_called_once_with(502)


class StartHostAndCfgTests(unittest.TestCase):
    def test_local_gui_uses_filename_and_checks_listener_before_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _make_fake_env(Path(tmp))
            config = "<MainConfig><MVPServerIP>local</MVPServerIP><StartProject/><AutoRun>{}</AutoRun></MainConfig>"
            cfg.cfg_path.write_text(config.format("true"), encoding="utf-8")
            self.assertEqual(win_ui.start_host(cfg, project="demo", dry_run=True)["load_method"], "dialog")
            cfg.cfg_path.write_text(config.format("false"), encoding="utf-8")
            plan = win_ui.start_host(cfg, project="demo", dry_run=True)
            self.assertEqual(plan["load_method"], "StartProject")
            self.assertEqual(win_ui.cfg_values(cfg.cfg_path)["StartProject"], "")
            with (
                mock.patch.object(win_ui, "running_processes", return_value=[]),
                mock.patch.object(win_ui, "_popen_host", return_value=SimpleNamespace(pid=42)),
                mock.patch.object(win_ui, "_confirm_login_and_wait_main", return_value=(False, 10)),
                mock.patch.object(win_ui, "send_command") as dialog,
                mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
                mock.patch.object(hc, "listening_endpoints_for_exe", return_value=[{"pid": 42, "port": 18066}]) as ports,
                mock.patch.object(hc, "get_attributes", return_value={"组件管理器.当前工程名称": "demo.xml"}),
                mock.patch.object(hc, "get_components", return_value=["检测器-1"]) as tree,
                mock.patch.object(hc, "set_attributes_verified") as write,
            ):
                result = win_ui.start_host(cfg, project="demo")
                self.assertEqual(result["load_method"], "StartProject")
                self.assertEqual(win_ui.cfg_values(cfg.cfg_path)["StartProject"], "demo.xml")
                tree.assert_called_once()
                ports.return_value = [{"pid": 43, "port": 18066}]
                with self.assertRaisesRegex(RuntimeFailure, "18066"):
                    win_ui.start_host(cfg, project="demo", run=True)
                dialog.assert_not_called()
                write.assert_not_called()

    def test_console_loads_xml_filename_and_rejects_empty_tree_before_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _, _ = _make_fake_env(Path(tmp))
            (cfg.bin_dir / "MVP_Console.exe").write_bytes(b"MZ")
            config = cfg.bin_dir / "MVP_Console.cfg"
            config.write_text("<MainConfig><StartProject>old</StartProject></MainConfig>", encoding="utf-8")
            with (
                mock.patch.object(win_ui, "running_processes", return_value=[]),
                mock.patch.object(win_ui, "_popen_host", return_value=SimpleNamespace(pid=11)),
                mock.patch.object(hc, "listening_endpoints_for_exe", return_value=[{"pid": 11, "port": 18066}]),
                mock.patch.object(hc, "discover_base", return_value="native://127.0.0.1:18066"),
                mock.patch.object(hc, "get_attributes", return_value={
                    "组件管理器.当前工程名称": "demo.xml", "组件管理器.工作状态": "1",
                }),
                mock.patch.object(hc, "get_components", return_value=[]),
                mock.patch.object(hc, "set_attributes_verified") as write,
            ):
                with self.assertRaisesRegex(RuntimeFailure, "组件树为空"):
                    win_ui.start_host(cfg, target="console", project="demo", run=True)
                self.assertEqual(win_ui.cfg_values(config)["StartProject"], "demo.xml")
                write.assert_not_called()

    def test_start_host_full_flow_with_webapi_retry_and_camera_autostart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=5555)
            phase = {"state": "login", "running_procs": False}
            text_box: dict[int, str] = {}
            attrs_written: list[tuple[str, str]] = []
            discover_calls = {"n": 0}
            work_state = {"val": "空闲状态"}

            def fake_running(_exe: Path):
                return [proc] if phase["running_procs"] else []

            def fake_popen(_exe: Path, _cwd: Path, _mode: str):
                phase["running_procs"] = True
                return proc

            def fake_top(_pid: int):
                if phase["state"] == "login":
                    return [(101, "登录", "#32770", True)]
                if phase["state"] == "main":
                    return [(102, "MVPlatform", "AfxMain", True)]
                if phase["state"] == "open_dlg":
                    return [(102, "MVPlatform", "AfxMain", True), (103, "打开工程", "#32770", True)]
                return [(102, "MVPlatform - demo.xml", "AfxMain", True)]

            def fake_children(hwnd: int):
                if hwnd == 101:
                    return [(1011, "确 定", "Button")]
                if hwnd == 103:
                    return [(1031, "", "Edit"), (1032, "确定", "Button")]
                return []

            def fake_click(hwnd: int) -> bool:
                if hwnd == 1011:
                    phase["state"] = "main"
                elif hwnd == 1032:
                    phase["state"] = "loaded"
                return True

            def fake_send_cmd(hwnd: int, cmd: int) -> None:
                if hwnd == 102 and cmd == win_ui.ID_FILE_OPEN:
                    phase["state"] = "open_dlg"

            def fake_discover(_exe: Path, **_kw):
                discover_calls["n"] += 1
                if discover_calls["n"] < 2:
                    raise RuntimeFailure("not listening yet")
                return "http://127.0.0.1:8090/mvp/"

            def fake_get_attrs(_base: str, keys: list[str]):
                mapping = {
                    "组件管理器.当前工程名称": "demo.xml",
                    "组件管理器.工作状态": work_state["val"],
                    "虚拟相机设备-1.启停开关": "false",
                }
                return {k: mapping.get(k) for k in keys}

            def fake_set_attrs(_base: str, pairs: list[tuple[str, str]]):
                attrs_written.extend(pairs)
                for k, v in pairs:
                    if k == "组件管理器.启停开关" and v == "true":
                        work_state["val"] = "正在运行"
                return {"writes": [{"key": k, "readback": v} for k, v in pairs]}

            with contextlib.ExitStack() as stack:
                for p in (
                    mock.patch("vision_cli.win_ui.running_processes", side_effect=fake_running),
                    mock.patch("vision_cli.win_ui.is_admin", return_value=True),
                    mock.patch("vision_cli.win_ui._popen_host", side_effect=fake_popen),
                    mock.patch("vision_cli.win_ui.top_windows", side_effect=fake_top),
                    mock.patch("vision_cli.win_ui.child_windows", side_effect=fake_children),
                    mock.patch("vision_cli.win_ui.is_window_visible", return_value=True),
                    mock.patch("vision_cli.win_ui.ctrl_id", return_value=win_ui.IDC_EDIT_FILENAME),
                    mock.patch("vision_cli.win_ui.dlg_item", return_value=None),
                    mock.patch("vision_cli.win_ui.send_command", side_effect=fake_send_cmd),
                    mock.patch("vision_cli.win_ui.set_window_text", side_effect=lambda h, v: text_box.__setitem__(h, v) or True),
                    mock.patch("vision_cli.win_ui.get_window_text", side_effect=lambda h: text_box.get(h, "")),
                    mock.patch("vision_cli.win_ui.click_button", side_effect=fake_click),
                    mock.patch("vision_cli.win_ui.is_iconic", return_value=True),
                    mock.patch("vision_cli.win_ui.window_rect", return_value=(-21333, -21333, -21000, -21000)),
                    mock.patch("vision_cli.win_ui.bring_on_screen", return_value={"hwnd": 102, "moved": True, "to": (40, 40, 1320, 840)}),
                    mock.patch("vision_cli.host_client.discover_base", side_effect=fake_discover),
                    mock.patch("vision_cli.host_client.get_attributes", side_effect=fake_get_attrs),
                    mock.patch("vision_cli.host_client.set_attributes_verified", side_effect=fake_set_attrs),
                    mock.patch("vision_cli.host_client.get_components", return_value=["组件管理器", "虚拟相机设备-1"]),
                    mock.patch("time.sleep"),
                ):
                    stack.enter_context(p)
                res = win_ui.start_host(cfg, project="demo", run=True, window_mode="normal")
            self.assertTrue(res["started"])
            self.assertEqual(res["state"], "正在运行")
            self.assertGreaterEqual(discover_calls["n"], 2)
            self.assertIn(("组件管理器.启停开关", "true"), attrs_written)
            self.assertIn(("虚拟相机设备-1.启停开关", "true"), attrs_written)
            self.assertTrue(res["window_restore"]["moved"])

    def test_cfg_detects_bomless_utf16_and_escapes_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            content = "<MainConfig>\n  <StartProject><Val>old</Val></StartProject>\n</MainConfig>\n"
            cfg.cfg_path.write_bytes(content.encode("utf-16-le"))
            with mock.patch("vision_cli.win_ui.running_processes", return_value=[]):
                res = win_ui.cfg_set(cfg, [("StartProject", "A&B<1>")], apply=True)
            self.assertTrue(res["applied"])
            self.assertEqual(res["encoding"], "utf-16-le")
            raw_after = cfg.cfg_path.read_bytes().decode("utf-16-le")
            self.assertIn("<Val>A&amp;B&lt;1&gt;</Val>", raw_after)
            # Idempotent call makes no changes
            res2 = win_ui.cfg_set(cfg, [("StartProject", "")], apply=False)
            self.assertFalse(res2["unchanged"])


class PolicyGateHostTests(unittest.TestCase):
    def test_bad_status_line_on_binary_port_is_caught_and_skips_to_webapi(self) -> None:
        exe = Path(r"D:\fake\MVPlatform.exe")

        def fake_post(url: str, payload, *, timeout=3.0, expect_json=True):
            if ":18066/" in url:
                raise http.client.BadStatusLine("Connected by client!")
            return 200, {"compNames": ["组件管理器"]}

        with (
            mock.patch("vision_cli.host_client.listening_ports_for_exe", return_value=[18066, 8090]),
            mock.patch("urllib.request.urlopen") as m_open,
        ):
            def _open(req, timeout=3.0):
                if ":18066/" in req.full_url:
                    raise http.client.BadStatusLine("Connected by client!")
                resp = mock.MagicMock()
                resp.status = 200
                resp.read.return_value = json.dumps({"compNames": ["组件管理器"]}).encode("utf-8")
                resp.__enter__.return_value = resp
                return resp

            m_open.side_effect = _open
            base = hc.discover_base(exe)
        self.assertEqual(base, "http://127.0.0.1:8090/mvp/")

    def test_wait_project_loaded_fails_fast_on_cmarkup_log_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, _proj = _make_fake_env(Path(tmp))
            ext_proj = Path(tmp) / "outside" / "ext.xml"
            ext_proj.parent.mkdir()
            xs.ProjectDocument.blank(ext_proj).commit(apply=True, backup_root=cfg.backup_dir)
            log_path = win_ui._today_log_path(cfg)
            log_path.write_bytes("* 20-00-00-000 startup\n".encode("gbk"))
            before = win_ui._log_size(cfg)
            with log_path.open("ab") as fh:
                fh.write("* 20-00-01-000 CMarkupPlus 恢复文件失败: [0]\n".encode("gbk"))

            proc = SimpleNamespace(pid=777)
            with (
                mock.patch("vision_cli.win_ui.running_processes", return_value=[proc]),
                mock.patch("vision_cli.win_ui.top_windows", return_value=[(100, "MVPlatform - ext.xml", "Afx", True)]),
                mock.patch("vision_cli.win_ui.child_windows", return_value=[]),
            ):
                with self.assertRaises(RuntimeFailure) as ctx:
                    win_ui._wait_project_loaded(exe, ext_proj, cfg=cfg, log_before=before, timeout=5.0)
            self.assertIn("CMarkupPlus", str(ctx.exception))
            self.assertIn("Project", str(ctx.exception))

    def test_get_image_without_img_type_and_empty_imgdata(self) -> None:
        raw = b"\xff\xd8\xff\xe0dummyjpg"
        b64 = base64.b64encode(raw).decode("ascii")
        resp_ok = {
            "attrNames": ["图像检测器-3.输出图像"],
            "imgWidth": [648],
            "imgHeight": [492],
            "imgData": [b64],
        }
        with mock.patch("vision_cli.host_client.post_json", return_value=(200, resp_ok)):
            img = hc.get_image("http://127.0.0.1:8090/mvp/", "图像检测器-3.输出图像", out_fmt="jpg")
        self.assertIsNotNone(img)
        assert img is not None
        self.assertEqual(img.img_type, "jpg")
        self.assertEqual(img.raw_bytes, raw)

        resp_empty = {
            "attrNames": ["图像检测器-3.输出图像"],
            "imgWidth": [648],
            "imgHeight": [492],
            "imgData": [""],
        }
        with mock.patch("vision_cli.host_client.post_json", return_value=(200, resp_empty)):
            self.assertIsNone(hc.get_image("http://127.0.0.1:8090/mvp/", "图像检测器-3.输出图像"))

    def test_remove_tool_purge_renamed_instance_cleans_factory(self) -> None:
        raw = xs.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            + xs._BLANK_MANAGER
            + '<Component name="图像检测器" type="2">\r\n<创建的组件 type="1">\r\n<Val>图像检测器-3;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
            + '<Component name="图像检测器-3" type="2">\r\n<图像处理对象列表 type="1">\r\n<Val>自定义预处理-5;</Val>\r\n</图像处理对象列表>\r\n</Component>\r\n'
            + '<Component name="图像预处理工具" type="2">\r\n<创建的组件 type="1">\r\n<Val>自定义预处理-5;</Val>\r\n</创建的组件>\r\n</Component>\r\n'
            + '<Component name="自定义预处理-5" type="2">\r\n<用户注释 type="1">\r\n<Val>test</Val>\r\n</用户注释>\r\n</Component>\r\n'
        )
        doc = xs.ProjectDocument(path=Path("fake.xml"), text=raw, baseline=raw)
        doc.remove_tool("图像检测器-3", "自定义预处理-5", purge=True)
        comps = xs.top_component_map(doc.text)
        self.assertNotIn("自定义预处理-5", comps)
        self.assertEqual(xs.get_list(comps["图像预处理工具"], "创建的组件"), [])


class HostAutoStartAttachTests(unittest.TestCase):
    def test_webapi_only_after_run_uses_start_project_menu_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            cfg.cfg_path.write_text(
                "<MainConfig><MVPServerIP>local</MVPServerIP><StartProject/><AutoRun>false</AutoRun></MainConfig>",
                encoding="utf-8",
            )
            proc = SimpleNamespace(pid=77)
            phase = {"menu": False}

            def fake_discover(_exe, **_kw):
                if not phase["menu"]:
                    raise RuntimeFailure("webapi not listening before project run")
                return "http://127.0.0.1:80/mvp/"

            def fake_menu(_exe):
                phase["menu"] = True
                return {"method": "menu_command", "command_id": 123, "label": "启动工程"}

            with (
                mock.patch.object(win_ui, "running_processes", return_value=[]),
                mock.patch.object(win_ui, "_popen_host", return_value=proc),
                mock.patch.object(win_ui, "_confirm_login_and_wait_main", return_value=(False, 10)),
                mock.patch.object(win_ui, "_start_project_via_menu", side_effect=fake_menu) as menu,
                mock.patch.object(hc, "discover_base", side_effect=fake_discover),
                mock.patch.object(hc, "get_attributes", return_value={
                    "组件管理器.当前工程名称": "demo.xml", "组件管理器.工作状态": "正在运行",
                }),
                mock.patch.object(hc, "get_components", return_value=["组件管理器"]),
                mock.patch.object(hc, "set_attributes_verified") as write,
                mock.patch("time.sleep"),
            ):
                result = win_ui.start_host(cfg, project="demo", run=True)
            self.assertTrue(result["started"])
            self.assertEqual(result["state"], "正在运行")
            self.assertEqual(result["menu_start"]["label"], "启动工程")
            self.assertEqual(result["load_method"], "StartProject")
            menu.assert_called_once()
            write.assert_not_called()

    def test_start_host_attaches_running_host_and_runs_stopped_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=88)
            state = {"val": "空闲状态"}

            def fake_set(_base, pairs):
                for k, v in pairs:
                    if k == "组件管理器.启停开关" and v == "true":
                        state["val"] = "正在运行"
                return {"writes": []}

            with (
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch.object(win_ui, "_ensure_uipi_for_procs"),
                mock.patch.object(win_ui, "_confirm_login_and_wait_main", return_value=(False, 10)),
                mock.patch.object(hc, "discover_base", return_value="http://127.0.0.1:80/mvp/"),
                mock.patch.object(hc, "get_attributes", side_effect=lambda _b, keys: {
                    "组件管理器.当前工程名称": "demo.xml",
                    "组件管理器.工作状态": state["val"],
                }),
                mock.patch.object(hc, "get_components", return_value=["组件管理器"]),
                mock.patch.object(hc, "set_attributes_verified", side_effect=fake_set) as write,
                mock.patch.object(win_ui, "_popen_host") as popen,
                mock.patch("time.sleep"),
            ):
                result = win_ui.start_host(cfg, project="demo", run=True)
            self.assertTrue(result["attached"])
            self.assertTrue(result["already_running"])
            self.assertEqual(result["state"], "正在运行")
            self.assertEqual(result["load_method"], "attach")
            popen.assert_not_called()
            self.assertIn(("组件管理器.启停开关", "true"), write.call_args.args[1])

    def test_start_host_attaches_running_host_without_project_by_opening_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _exe, _proj = _make_fake_env(Path(tmp))
            proc = SimpleNamespace(pid=99)
            phase = {"opened": False}

            def fake_discover(_exe, **_kw):
                if not phase["opened"]:
                    raise RuntimeFailure("no webapi")
                return "http://127.0.0.1:80/mvp/"

            def fake_open(*_a, **_kw):
                phase["opened"] = True
                return {"opened": True, "load_method": "dialog"}

            with (
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch.object(win_ui, "_ensure_uipi_for_procs"),
                mock.patch.object(win_ui, "_confirm_login_and_wait_main", return_value=(False, 10)),
                mock.patch.object(win_ui, "open_project", side_effect=fake_open) as opener,
                mock.patch.object(hc, "discover_base", side_effect=fake_discover),
                mock.patch.object(hc, "get_attributes", return_value={
                    "组件管理器.当前工程名称": "demo.xml", "组件管理器.工作状态": "正在运行",
                }),
                mock.patch.object(hc, "get_components", return_value=["组件管理器"]),
                mock.patch.object(hc, "set_attributes_verified"),
                mock.patch("time.sleep"),
            ):
                result = win_ui.start_host(cfg, project="demo", run=True)
            self.assertTrue(result["attached"])
            self.assertTrue(result["opened"])
            self.assertEqual(result["load_method"], "attach_open")
            opener.assert_called_once()
            self.assertEqual(opener.call_args.kwargs["backend"], "auto")


if __name__ == "__main__":
    unittest.main()
