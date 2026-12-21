"""Isolated tests for interactive-session scheduling and host window diagnostics.

These tests never create a real scheduled task, never prompt for UAC, and never
require a GUI: ``schtasks`` / ``subprocess`` / session probes are mocked.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HARNESS_ROOT = Path(__file__).resolve().parents[1]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from vision_cli import session_runner, ui_scripts, win_ui, xml_store as xs  # noqa: E402
from vision_cli.config import RuntimeConfig  # noqa: E402
from vision_cli.domains import doctor as doctor_dom, host as host_dom  # noqa: E402
from vision_cli.errors import RuntimeFailure, UsageError, ValidationError  # noqa: E402


def _make_cfg(tmp: Path) -> RuntimeConfig:
    bin_dir = tmp / "bin"
    project_dir = bin_dir / "Project"
    state_dir = tmp / "state"
    for path in (project_dir, bin_dir / "log", bin_dir / "Com_dll", state_dir):
        path.mkdir(parents=True, exist_ok=True)
    (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
    (project_dir / "demo.xml").write_text("<Project/>", encoding="utf-8")
    return RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)


_PARA_ALL_KEYS = ("图像宽度", "图像高度", "图像格式", "触发模式", "触发源")


def _make_preflight_cfg(tmp: Path) -> RuntimeConfig:
    """Env that supports ``host start`` strict/resource-aware preflight."""
    bin_dir = tmp / "bin"
    project_dir = bin_dir / "Project"
    com_dll = bin_dir / "Com_dll"
    for path in (project_dir, com_dll, bin_dir / "log", tmp / "state"):
        path.mkdir(parents=True, exist_ok=True)
    for lib in ("BasePackage", "PowerCV", "TCCScript"):
        (com_dll / f"{lib}.dll").write_bytes(b"MZ")
    (bin_dir / "MVPlatform.exe").write_bytes(b"MZ")
    (bin_dir / "MVPlatform.cfg").write_text(
        "<MainConfig>\n  <StartProject><Val></Val></StartProject>\n</MainConfig>\n",
        encoding="utf-8",
    )
    return RuntimeConfig.load(
        bin_dir=bin_dir, project_dir=project_dir, state_dir=tmp / "state"
    )


def _write_camera_project(cfg: RuntimeConfig, name: str, para_file: str) -> Path:
    text = (
        "<VerifyFileLen>" + "0" * 16 + "</VerifyFileLen>\r\n"
        + xs._BLANK_MANAGER
        + '<Component name="通用相机组件-3" type="2">\r\n'
        + '<选择相机设备 type="1">\r\n<Val>CamTop</Val>\r\n</选择相机设备>\r\n'
        + f'<参数描述文件 type="1">\r\n<Val>{para_file}</Val>\r\n</参数描述文件>\r\n'
        + "</Component>\r\n"
    )
    path = cfg.project_dir / f"{name}.xml"
    # Write bytes so Windows text-mode newline translation cannot change the
    # GBK VerifyFileLen computed above.
    path.write_bytes(xs.recalc_verify_len(text).encode("utf-8"))
    return path


def _write_para(cfg: RuntimeConfig, name: str, keys: tuple[str, ...]) -> Path:
    children = "".join(f'  <{key} type="int" NodeName="{key}"/>\n' for key in keys)
    path = cfg.bin_dir / name
    path.write_text(f"<AttributeMap>\n{children}</AttributeMap>\n", encoding="utf-8")
    return path


class _ProcResult:
    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class SessionRunnerHelperTests(unittest.TestCase):
    def test_cmd_wrapper_redirects_and_captures_exit_code(self) -> None:
        text = session_runner.build_cmd_wrapper(
            ["cmd", "/c", "echo", "100%"],
            out_path=Path(r"C:\tmp\out.txt"),
            err_path=Path(r"C:\tmp\err.txt"),
            code_path=Path(r"C:\tmp\code.txt"),
            workdir=Path(r"C:\tmp"),
        )
        self.assertIn('cd /d "C:\\tmp"', text)
        # Literal percent must be doubled for cmd.exe; our own %VCLI_RC% stays single.
        self.assertIn("echo 100%%", text)
        self.assertIn('set "VCLI_RC=%ERRORLEVEL%"', text)
        self.assertIn('> "C:\\tmp\\out.txt" 2> "C:\\tmp\\err.txt"', text)
        self.assertIn('> "C:\\tmp\\code.txt" echo %VCLI_RC%', text)

    def test_schtasks_argv_contract(self) -> None:
        create = session_runner.build_schtasks_create_argv("T1", Path(r"C:\tmp\run.cmd"))
        self.assertEqual(create[:2], ["schtasks.exe", "/Create"])
        self.assertIn("/SC", create)
        self.assertEqual(create[create.index("/SC") + 1], "ONCE")
        self.assertEqual(create[create.index("/ST") + 1], "00:00")
        self.assertIn("/IT", create)
        self.assertEqual(create[create.index("/RL") + 1], "HIGHEST")
        self.assertEqual(create[-1], "/F")
        self.assertIn('"C:\\tmp\\run.cmd"', create)
        limited = session_runner.build_schtasks_create_argv("T1", "run.cmd", elevated=False)
        self.assertEqual(limited[limited.index("/RL") + 1], "LIMITED")
        self.assertEqual(session_runner.build_schtasks_run_argv("T1"), ["schtasks.exe", "/Run", "/TN", "T1"])
        self.assertEqual(
            session_runner.build_schtasks_delete_argv("T1"),
            ["schtasks.exe", "/Delete", "/TN", "T1", "/F"],
        )

    def test_resolve_session(self) -> None:
        with mock.patch.object(session_runner, "active_console_session_id", return_value=3):
            self.assertEqual(session_runner.resolve_session("interactive"), 3)
            self.assertEqual(session_runner.resolve_session(None), 3)
            self.assertEqual(session_runner.resolve_session("0"), 0)
        with self.assertRaises(UsageError):
            session_runner.resolve_session("not-a-session")

    def test_plan_session_run_is_preview_only(self) -> None:
        with (
            mock.patch.object(session_runner, "resolve_session", return_value=1),
            mock.patch.object(session_runner, "current_user", return_value="tester"),
            mock.patch.object(session_runner, "is_user_logged_on", return_value=True),
        ):
            plan = session_runner.plan_session_run(["cmd", "/c", "echo", "hi"])
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["effect_tier"], "previewed")
        self.assertEqual(plan["command"], ["cmd", "/c", "echo", "hi"])
        self.assertEqual(plan["run_level"], "HIGHEST")
        self.assertIn("/IT", plan["schtasks_create_argv"])

    def test_run_in_session_refuses_when_user_not_logged_on(self) -> None:
        calls: list[list[str]] = []
        with (
            mock.patch.object(session_runner, "resolve_session", return_value=1),
            mock.patch.object(session_runner, "current_user", return_value="tester"),
            mock.patch.object(session_runner, "is_user_logged_on", return_value=False),
            mock.patch.object(session_runner, "subprocess") as sp,
        ):
            with self.assertRaises(RuntimeFailure) as ctx:
                session_runner.run_in_session(["cmd", "/c", "echo", "hi"])
        self.assertIn("未登录", str(ctx.exception))
        sp.run.assert_not_called()
        self.assertEqual(calls, [])

    def test_run_in_session_runs_and_always_deletes_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / "stdout.txt").write_text("hello", encoding="utf-8")
            (workdir / "stderr.txt").write_text("", encoding="utf-8")
            (workdir / "exit_code.txt").write_text("0", encoding="utf-8")
            calls: list[list[str]] = []

            def fake_run(argv, **_kwargs):
                calls.append([str(x) for x in argv])
                return _ProcResult(0)

            with (
                mock.patch.object(session_runner, "resolve_session", return_value=1),
                mock.patch.object(session_runner, "current_user", return_value="tester"),
                mock.patch.object(session_runner, "is_user_logged_on", return_value=True),
                mock.patch.object(session_runner.subprocess, "run", side_effect=fake_run),
            ):
                result = session_runner.run_in_session(
                    ["cmd", "/c", "echo", "hi"],
                    workdir=workdir,
                    timeout=2.0,
                    poll_interval=0.01,
                )
            self.assertTrue(result["applied"])
            self.assertEqual(result["returncode"], 0)
            self.assertEqual(result["stdout"], "hello")
            self.assertTrue((workdir / "run.cmd").is_file())
            verbs = [call[1] for call in calls if len(call) > 1]
            self.assertEqual(verbs, ["/Create", "/Run", "/Delete"])

    def test_run_in_session_deletes_task_when_run_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[list[str]] = []

            def fake_run(argv, **_kwargs):
                calls.append([str(x) for x in argv])
                if "/Run" in argv:
                    return _ProcResult(1, stderr="拒绝访问".encode("gbk"))
                return _ProcResult(0)

            with (
                mock.patch.object(session_runner, "resolve_session", return_value=1),
                mock.patch.object(session_runner, "current_user", return_value="tester"),
                mock.patch.object(session_runner, "is_user_logged_on", return_value=True),
                mock.patch.object(session_runner.subprocess, "run", side_effect=fake_run),
            ):
                with self.assertRaises(RuntimeFailure) as ctx:
                    session_runner.run_in_session(
                        ["cmd", "/c", "exit", "0"], workdir=Path(tmp)
                    )
            self.assertIn("启动会话计划任务失败", str(ctx.exception))
            self.assertTrue(any("/Delete" in call for call in calls))


class UiScriptTests(unittest.TestCase):
    def test_open_project_script_mentions_required_win32_flow(self) -> None:
        script = ui_scripts.open_project_script(
            process_id=1234,
            project_text="demo.xml",
            project_leaf="demo.xml",
            timeout_seconds=12,
            submit=True,
        )
        self.assertIn("0xE101", script)  # WM_COMMAND / ID_FILE_OPEN
        self.assertIn("1045", script)  # IDC_EDIT_FILENAME
        self.assertIn("GetDlgItem", script)
        self.assertIn("SendTextMsg", script)  # WM_SETTEXT
        self.assertIn("'demo.xml'", script)
        self.assertIn("[bool]$Submit = $true", script)

    def test_screenshot_and_modules_scripts(self) -> None:
        shot = ui_scripts.capture_screenshot_script(r"C:\tmp\shot.png")
        self.assertIn("System.Drawing", shot)
        self.assertIn("Png", shot)
        self.assertIn("'C:\\tmp\\shot.png'", shot)
        modules = ui_scripts.modules_script(pid=99)
        self.assertIn("Get-Process -Id 99", modules)
        self.assertIn("Modules", modules)

    def test_powershell_argv_is_encoded(self) -> None:
        argv = ui_scripts.powershell_argv("Write-Output hi")
        self.assertIn("-EncodedCommand", argv)
        self.assertIn("-NoProfile", argv)


class DoctorSessionTests(unittest.TestCase):
    def test_reports_session_integrity_and_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            proc = SimpleNamespace(pid=777)
            with (
                mock.patch.object(session_runner, "current_user", return_value="tester"),
                mock.patch.object(session_runner, "current_session_id", return_value=0),
                mock.patch.object(session_runner, "active_console_session_id", return_value=1),
                mock.patch.object(session_runner, "enumerate_sessions", return_value=[]),
                mock.patch.object(session_runner, "logged_on_users", return_value=[{"name": "tester", "session_id": 1}]),
                mock.patch.object(session_runner, "process_session_id", return_value=1),
                mock.patch.object(session_runner, "window_station_info", return_value={"window_station": "Service-0x0-3e7$", "desktop": "Default"}),
                mock.patch.object(doctor_dom, "_token_integrity_level", return_value={"sid": "S-1-16-8192", "rid": 0x2000, "name": "medium"}),
                mock.patch.object(doctor_dom, "_openssh_info", return_value={"client": True, "server": False, "service_state": "not_installed", "port_22_listening": False}),
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch("vision_cli.elevate.is_admin", return_value=False),
                mock.patch("vision_cli.elevate.is_process_elevated", return_value=False),
            ):
                result = doctor_dom.doctor_session(cfg)
            data = result.data
            self.assertEqual(data["session_id"], 0)
            self.assertTrue(data["is_session0"])
            self.assertEqual(data["active_console_session"], 1)
            self.assertEqual(data["integrity"]["name"], "medium")
            self.assertEqual(data["window_station"], "Service-0x0-3e7$")
            self.assertFalse(data["host"]["same_session"])
            self.assertEqual(data["host"]["sessions"], [{"pid": 777, "session": 1, "same_session": False}])
            self.assertTrue(data["warnings"])
            self.assertEqual(result.returncode, 0)


class HostDiagnosticDomainTests(unittest.TestCase):
    def test_host_windows_uses_running_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            proc = SimpleNamespace(pid=555)
            rows = [{"hwnd": 10, "title": "登录", "class_name": "#32770", "visible": True, "enabled": True, "pid": 555}]
            with (
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch.object(win_ui, "list_windows", return_value=rows) as list_mock,
            ):
                result = host_dom.host_windows(cfg)
            list_mock.assert_called_once_with([555])
            self.assertEqual(result.data["count"], 1)
            self.assertEqual(result.data["windows"], rows)

    def test_host_modules_filters_and_reports_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            proc = SimpleNamespace(pid=556)
            payload = {"pid": 556, "source": "powershell", "count": 1, "modules": [{"name": "WebApi.dll", "path": r"C:\x\WebApi.dll"}]}
            with (
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch.object(win_ui, "list_process_modules", return_value=payload) as mod_mock,
            ):
                result = host_dom.host_modules(cfg, match="WebApi")
            mod_mock.assert_called_once_with(556, match="WebApi")
            self.assertEqual(result.data["source"], "powershell")

    def test_list_process_modules_falls_back_to_powershell(self) -> None:
        rows = [{"name": "WebApi.dll", "path": r"C:\x\WebApi.dll"}, {"name": "other.dll", "path": r"C:\x\other.dll"}]
        with (
            mock.patch.object(win_ui, "_modules_via_psapi", return_value=(None, "access denied")),
            mock.patch.object(win_ui, "_modules_via_powershell", return_value=(rows, "")),
        ):
            data = win_ui.list_process_modules(42, match="webapi")
        self.assertEqual(data["source"], "powershell")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["modules"][0]["name"], "WebApi.dll")

    def test_host_exec_session_preview_strips_separator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            captured: dict[str, object] = {}

            def fake_plan(command, **_kwargs):
                captured["command"] = list(command)
                return {
                    "task_name": "T", "command": list(command), "command_line": "cmd /c echo hi",
                    "session": 1, "run_level": "HIGHEST", "applied": False,
                    "schtasks_create_argv": [], "schtasks_run_argv": [], "schtasks_delete_argv": [],
                }

            with mock.patch.object(session_runner, "plan_session_run", side_effect=fake_plan):
                result = host_dom.host_exec_session(cfg, ["--", "cmd", "/c", "echo", "hi"], apply=False)
            self.assertEqual(captured["command"], ["cmd", "/c", "echo", "hi"])
            self.assertFalse(result.data["applied"])
            self.assertEqual(result.data["effect_tier"], "previewed")

    def test_host_exec_session_apply_returns_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            with mock.patch.object(
                session_runner, "run_in_session",
                return_value={"returncode": 0, "task_name": "T", "session": 1, "stdout": "", "stderr": ""},
            ):
                result = host_dom.host_exec_session(cfg, ["cmd", "/c", "echo", "hi"], apply=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.data["effect_tier"], "applied_to_system")


class ScreenshotRoutingTests(unittest.TestCase):
    def test_direct_when_already_in_target_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shot.png"
            out.write_bytes(b"png")
            with (
                mock.patch.object(session_runner, "resolve_session", return_value=1),
                mock.patch.object(session_runner, "current_session_id", return_value=1),
                mock.patch.object(win_ui.subprocess, "run", return_value=_ProcResult(0, stdout=b'{"ok":true}')),
            ):
                data = win_ui.capture_desktop(out)
            self.assertEqual(data["mode"], "direct")
            self.assertEqual(data["session"], 1)
            self.assertEqual(data["size"], 3)

    def test_uses_scheduled_task_when_session_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "shot.png"
            out.write_bytes(b"png")
            run_result = {"returncode": 0, "stdout": '{"ok":true}', "stderr": "", "task_name": "T", "session": 1}
            with (
                mock.patch.object(session_runner, "resolve_session", return_value=1),
                mock.patch.object(session_runner, "current_session_id", return_value=0),
                mock.patch.object(session_runner, "run_in_session", return_value=run_result) as run_mock,
                mock.patch.object(win_ui.subprocess, "run") as local_run,
            ):
                data = win_ui.capture_desktop(out)
            local_run.assert_not_called()
            run_mock.assert_called_once()
            self.assertEqual(data["mode"], "scheduled_task")


class OpenProjectBackendTests(unittest.TestCase):
    def test_powershell_backend_submits_and_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            proc = SimpleNamespace(pid=444)
            stdout = json.dumps({
                "ok": True, "submitted": True, "loaded": True, "stage": "submitted",
                "login_clicked": True, "main_hwnd": 10, "login_hwnd": 9, "dialog_hwnd": 11,
                "title": "MVPlatform - demo.xml", "popup_text": "", "project_text": "demo.xml",
            })
            with (
                mock.patch.object(win_ui, "running_processes", return_value=[proc]),
                mock.patch.object(win_ui, "_log_size", return_value=0),
                mock.patch.object(win_ui, "_wait_project_loaded", return_value={"matched_by": "webapi", "project": "demo.xml"}),
                mock.patch.object(
                    session_runner, "run_in_session",
                    return_value={"returncode": 0, "stdout": stdout, "stderr": "", "task_name": "T", "session": 1},
                ) as run_mock,
            ):
                result = win_ui.open_project(cfg, "demo", backend="powershell")
            self.assertEqual(result["backend"], "powershell")
            self.assertTrue(result["opened"])
            self.assertEqual(result["dialog_text"], "demo.xml")
            kwargs = run_mock.call_args.kwargs
            self.assertEqual(kwargs["session"], "interactive")
            self.assertTrue(kwargs["elevated"])

    def test_auto_falls_back_on_cross_session_dialog_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            with (
                mock.patch.object(win_ui, "_open_project_native", side_effect=RuntimeFailure("未能打开 MVPlatform 文件选择对话框")),
                mock.patch.object(win_ui, "_open_project_powershell", return_value={"opened": True, "backend": "powershell"}),
            ):
                result = win_ui.open_project(cfg, "demo", backend="auto")
            self.assertEqual(result["fallback_from"], "native")
            self.assertIn("未能打开", result["native_error"])

    def test_auto_does_not_hide_unrelated_native_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            with (
                mock.patch.object(win_ui, "_open_project_native", side_effect=RuntimeFailure("工程无权访问")),
                mock.patch.object(win_ui, "_open_project_powershell") as ps_mock,
            ):
                with self.assertRaises(RuntimeFailure):
                    win_ui.open_project(cfg, "demo", backend="auto")
            ps_mock.assert_not_called()

    def test_native_backend_is_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_cfg(Path(tmp))
            with mock.patch.object(win_ui, "_open_project_native", return_value={"opened": True, "backend": "native"}) as native_mock:
                result = win_ui.open_project(cfg, "demo")
            native_mock.assert_called_once()
            self.assertEqual(result["backend"], "native")


class CameraParaPreflightTests(unittest.TestCase):
    def test_reports_missing_file_and_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "cam_demo", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", ("触发模式", "触发源"))
            result = host_dom.camera_para_preflight(cfg, "cam_demo")
            self.assertEqual(result["checked"], 1)
            entry = result["files"][0]
            self.assertEqual(entry["name"], "HikPara.xml")
            self.assertTrue(entry["exists"])
            self.assertEqual(set(entry["missing_keys"]), {"图像宽度", "图像高度", "图像格式"})
            self.assertFalse(entry["ok"])
            self.assertTrue(result["warnings"])

            _write_camera_project(cfg, "cam_missing", "MissingPara.xml")
            missing = host_dom.camera_para_preflight(cfg, "cam_missing")
            self.assertFalse(missing["files"][0]["exists"])
            self.assertTrue(any("缺失" in w for w in missing["warnings"]))

    def test_complete_para_file_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "cam_ok", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", _PARA_ALL_KEYS)
            result = host_dom.camera_para_preflight(cfg, "cam_ok")
            self.assertTrue(result["ok"])
            self.assertEqual(result["warnings"], [])
            self.assertEqual(result["files"][0]["missing_keys"], [])

    def test_host_start_dry_run_surfaces_para_warning_without_launch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "cam_demo", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", ("触发模式", "触发源"))
            with mock.patch("vision_cli.win_ui._popen_host") as popen:
                result = host_dom.host_start(cfg, project="cam_demo", dry_run=True)
            popen.assert_not_called()
            self.assertTrue(result.data["dry_run"])
            para = result.data["preflight"]["para"]
            self.assertTrue(para["files"])
            self.assertTrue(any("图像格式" in w for w in para["warnings"]))

    def test_para_warning_does_not_block_normal_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "cam_demo", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", ("触发模式", "触发源"))
            with (
                mock.patch.object(host_dom, "_collect_host_state", return_value={}),
                mock.patch("vision_cli.win_ui.start_host", return_value={"started": True, "pid": 1}) as start,
            ):
                result = host_dom.host_start(cfg, project="cam_demo")
            start.assert_called_once()
            self.assertTrue(result.data["started"])
            self.assertTrue(result.data["preflight"]["para"]["warnings"])

    def test_para_strict_turns_warning_into_validation_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "cam_demo", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", ("触发模式", "触发源"))
            with mock.patch("vision_cli.win_ui._popen_host") as popen:
                with self.assertRaises(ValidationError) as ctx:
                    host_dom.host_start(cfg, project="cam_demo", dry_run=True, para_strict=True)
            popen.assert_not_called()
            details = ctx.exception.details
            self.assertEqual(details["stage"], "preflight")
            self.assertTrue(details["para_strict"])
            self.assertTrue(details["para"]["warnings"])

    def test_doctor_infers_default_project_and_includes_camera_para(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_preflight_cfg(Path(tmp))
            _write_camera_project(cfg, "only_project", "HikPara.xml")
            _write_para(cfg, "HikPara.xml", ("触发模式", "触发源"))
            with (
                mock.patch("vision_cli.native_client.find_native_bridge", return_value=None),
                mock.patch("vision_cli.native_client.native_tcp_alive", return_value=False),
                mock.patch("vision_cli.native_client.native_health", return_value={}),
            ):
                result = doctor_dom.doctor(cfg)
            self.assertIn("camera_para", result.data)
            self.assertTrue(result.data["camera_para"]["warnings"])
            self.assertTrue(any(c["name"] == "camera_para" for c in result.data["checks"]))
            self.assertFalse(next(c for c in result.data["checks"] if c["name"] == "camera_para")["ok"])


if __name__ == "__main__":
    unittest.main()
