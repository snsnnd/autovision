import contextlib
import io
import json
import os
import runpy
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from mvpcli import (acpjob, acpops, attrops, cfgio, cli, editops, errors, fsutil, mvpops, paths,
                    procs, projectops, qappops, stateops, taskd, taskgate)


class CliContracts(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        out = contextlib.redirect_stdout(self.output)
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        err = contextlib.redirect_stderr(io.StringIO())
        err.__enter__()
        self.addCleanup(err.__exit__, None, None, None)
        for target, value in (("is_admin", True),):
            patcher = patch.object(cli.elevate, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_all_four_tool_groups_parse(self):
        parser = cli.build_parser()
        for command in (["mvp", "status"], ["qapp", "status"],
                        ["pcp", "status"], ["acp", "list"]):
            with self.subTest(command=command):
                self.assertTrue(callable(parser.parse_args(command).handler))

    def test_snap_attrs_distinguishes_defaults_explicit_empty_and_named(self):
        for option, expected in (([], None), (["--attrs", ""], []),
                                 (["--attrs", "实际均值, 区域位置"], ["实际均值", "区域位置"])):
            with self.subTest(option=option), patch.object(cli.snapops, "snap", return_value=0) as snap:
                self.assertEqual(cli.main(["mvp", "snap", "工具-1", "--json", *option]), 0)
                self.assertEqual(snap.call_args.args[1], expected)

    def test_route_set_json_is_single_machine_object(self):
        with patch.object(mvpops, "route_set", return_value=0) as route:
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture",
                "组件-1:发送槽", "组件-2:接收槽;", "--json"
            ]), 0)
        payload = json.loads(self.output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["operation"], "route_set")
        self.assertEqual(route.call_args.args[:4],
                         ("fixture", "组件-1:发送槽", "组件-2:接收槽;", False))
        self.assertEqual(route.call_args.kwargs,
                         {"create": False, "line": False, "slot_type": "1",
                          "clear": False, "line_points": None, "from_project": None})

    def test_route_set_json_validation_failure_is_single_object(self):
        with patch.object(mvpops, "route_set",
                          side_effect=SystemExit("已有连线类型冲突")):
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture",
                "组件-1:发送槽", "组件-2:接收槽;", "--json", "--apply"
            ]), 4)
        payload = json.loads(self.output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 4)
        self.assertEqual(payload["phase"], "validation")
        self.assertEqual(payload["error"], "已有连线类型冲突")
        self.assertTrue(payload["apply"])

    def test_route_set_json_runtime_failure_is_code_five(self):
        with patch.object(mvpops, "route_set",
                          side_effect=errors.RuntimeFailure("工程被宿主持有")):
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture",
                "组件-1:发送槽", "组件-2:接收槽;", "--json"
            ]), 5)
        payload = json.loads(self.output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 5)
        self.assertEqual(payload["phase"], "runtime")
        self.assertIn("工程被宿主持有", payload["error"])

    def test_route_set_json_preserves_conflict_exit_code_and_diagnostics(self):
        def held(*args, **kwargs):
            print("持有进程: MVPlatform")
            print("请先退出平台", file=cli.sys.stderr)
            raise SystemExit(3)

        with patch.object(mvpops, "route_set", side_effect=held):
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture", "组件-1:发送槽",
                "组件-2:接收槽;", "--apply", "--json"
            ]), 3)
        payload = json.loads(self.output.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["returncode"], 3)
        self.assertEqual(payload["phase"], "conflict")
        self.assertIn("MVPlatform", payload["output"])
        self.assertIn("请先退出平台", payload["stderr"])

    def test_route_set_json_reports_filesystem_failure(self):
        with patch.object(mvpops, "route_set", side_effect=PermissionError("文件不可写")):
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture", "组件-1:发送槽",
                "组件-2:接收槽;", "--json"
            ]), 5)
        payload = json.loads(self.output.getvalue())
        self.assertEqual(payload["phase"], "runtime")
        self.assertEqual(payload["returncode"], 5)
        self.assertIn("文件不可写", payload["error"])

    def test_route_set_json_captures_preview_output_without_leaking_text(self):
        def preview(*args, **kwargs):
            print("预览未写盘")
            return 0

        with patch.object(mvpops, "route_set", side_effect=preview):
            self.assertEqual(cli.main([
                "mvp", "route", "set", "fixture", "组件-1:发送槽",
                "组件-2:接收槽;", "--json"
            ]), 0)
        payload = json.loads(self.output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["apply"])
        self.assertEqual(payload["output"], "预览未写盘\n")

    def test_attr_set_handler_forwards_strict_json_and_explicit_url(self):
        with patch.object(cli.attrops, "set_attrs", return_value=0) as setter:
            self.assertEqual(cli.main([
                "mvp", "attr", "set", "组件.属性=1", "--strict", "--json",
                "--url", "http://test/mvp/", "--port", "8091"
            ]), 0)
        setter.assert_called_once_with(
            "http://test/mvp/", ["组件.属性=1"], select=None,
            persist_project=None, as_json=True, strict=True)

    def test_stop_no_persist_never_reads_or_applies_pending_plan(self):
        with patch.object(cli.stateops, "_project_name") as project, \
                patch.object(cli.procs, "stop", return_value=0) as stop, \
                patch.object(cli.persistops, "has_pending", return_value=True) as pending, \
                patch.object(cli.persistops, "apply_pending") as apply:
            self.assertEqual(cli.main(["mvp", "stop", "--discard", "--no-persist"]), 0)
        project.assert_not_called()
        pending.assert_not_called()
        apply.assert_not_called()
        stop.assert_called_once_with("mvp", force=False, timeout=cli.procs.WAIT_EXIT_S, save=False)

    def test_default_discard_retains_existing_explicit_persist_behavior(self):
        with patch.object(cli.stateops, "_project_name", return_value="fixture"), \
                patch.object(cli.procs, "stop", return_value=0), \
                patch.object(cli.persistops, "has_pending", return_value=True), \
                patch.object(cli.persistops, "apply_pending", return_value=0) as apply:
            self.assertEqual(cli.main(["mvp", "stop", "--discard"]), 0)
        apply.assert_called_once_with("fixture", apply=True)

    def test_help_does_not_need_host(self):
        with self.assertRaises(SystemExit) as error:
            cli.main(["--help"])
        self.assertEqual(error.exception.code, 0)


    def test_project_validation_propagates_problem_exit_code(self):
        with patch.object(projectops, "validate_file", return_value=(False, ["FAIL fixture"])), \
             patch.object(paths, "project_file", return_value=Path("fixture.xml")):
            self.assertEqual(cli.main(["project", "validate", "fixture"]), 4)

    def test_title_match_rejects_partial_and_corrupt_project_names(self):
        path = Path("gray.xml")
        self.assertTrue(mvpops._title_matches_project("MVPlatform - gray.xml", path))
        for title in ("MVPlatform - gray.xml4.xml", "MVPlatform - old_gray.xml", "gray.xml"):
            self.assertFalse(mvpops._title_matches_project(title, path))

    def test_strict_validation_is_available_under_both_entrypoints(self):
        with patch.object(projectops, "validate_file", return_value=(True, [])) as validate, \
             patch.object(paths, "project_file", return_value=Path("fixture.xml")):
            for prefix in ("mvp", "project"):
                self.assertEqual(cli.main([prefix, "validate", "fixture", "--strict", "--json"]), 0)
            self.assertEqual(validate.call_args_list[0].kwargs, {"strict": True})
            self.assertEqual(validate.call_args_list[1].kwargs, {"strict": True})

    def test_lifecycle_dry_run_does_not_write_cfg_or_launch_host(self):
        with patch.object(cli.cfgio, "set_values") as writer, \
             patch.object(cli.procs, "start", return_value=0) as start:
            self.assertEqual(cli.main(["qapp", "start", "--project", "fixture", "--dry-run"]), 0)
        writer.assert_not_called()
        start.assert_called_once_with("qapp", [], dry_run=True)

    def test_runtime_failure_uses_exit_code_5_and_json_error(self):
        with patch.object(cli.attrops, "get_attrs",
                          side_effect=errors.RuntimeFailure("WebApi 离线")):
            self.assertEqual(cli.main(["mvp", "attr", "get", "组件.属性", "--json"]), 5)
        payload = json.loads(self.output.getvalue())
        self.assertEqual(payload["returncode"], 5)
        self.assertIn("WebApi 离线", payload["error"])

    def test_eval_run_uses_same_auto_gateway_as_train_start(self):
        with patch.object(cli.elevate, "is_admin", return_value=False), \
             patch.object(cli.taskgate, "exists", return_value=True), \
             patch.object(cli.taskgate, "run", return_value=0) as gateway, \
             patch.object(cli.acpops, "eval_start", return_value=0) as direct:
            self.assertEqual(cli.main(["acp", "eval", "run", "fixture"]), 0)
        gateway.assert_called_once_with(["acp", "eval", "run", "fixture"])
        direct.assert_not_called()

    def test_gateway_rejects_arbitrary_file_or_log_commands(self):
        with self.assertRaises(ValueError):
            taskgate.validate_argv(["log", "show", "secret.log", "--out", "C:\\Windows\\x"])
        with self.assertRaises(ValueError):
            taskgate.validate_argv(["mvp", "shell"])
        self.assertEqual(taskgate.validate_argv(["mvp", "run", "start"]),
                         ["mvp", "run", "start"])

    def test_task_gateway_restricts_ui_command_and_screenshot_paths(self):
        with self.assertRaises(ValueError):
            taskgate.validate_argv(["ui", "list", "fixture"])
        with self.assertRaises(ValueError):
            taskgate.validate_argv(["ui", "window", "screenshot", "--out", "C:\\Windows\\x.png"])
        with self.assertRaises(ValueError):
            taskgate.validate_argv(["ui", "window", "screenshot", "--out", "..\\outside.png"])
        self.assertEqual(taskgate.validate_argv(["ui", "window", "screenshot", "--out", "artifacts\\x.png"]),
                         ["ui", "window", "screenshot", "--out", "artifacts\\x.png"])

        exe = str(Path(taskgate.sys.executable).resolve())
        script = str((taskgate.CLI_DIR / "mvpcli" / "taskd.py").resolve())
        user = taskgate.getpass.getuser()
        xml = ("<Task><Principals><Principal><UserId>%s</UserId></Principal></Principals>"
               "<Actions><Exec><Command>%s</Command><Arguments>\"%s\"</Arguments>"
               "</Exec></Actions></Task>" % (user, exe, script))
        self.assertTrue(taskgate._task_xml_matches(xml))
        sid_xml = xml.replace("<UserId>%s</UserId>" % user,
                             "<UserId>S-1-5-21-1-2-3-1001</UserId>")
        with patch.object(taskgate, "_current_user_sid", return_value="S-1-5-21-1-2-3-1001"):
            self.assertTrue(taskgate._task_xml_matches(sid_xml))
        self.assertFalse(taskgate._task_xml_matches(xml.replace("taskd.py", "other.py")))
        self.assertFalse(taskgate._task_xml_matches(xml.replace(user, "other-user")))

        with patch.dict(os.environ, {taskgate.WORKER_ENV: "1"}, clear=False), \
             patch.object(cli.elevate, "is_admin", return_value=False), \
             patch.object(cli.taskgate, "run") as gateway, \
             patch.object(cli.procs, "status", return_value={
                 "label": "MVP", "running": False, "pids": [], "exe": "", "exe_exists": True,
             }):
            self.assertEqual(cli.main(["mvp", "status"]), 0)
        gateway.assert_not_called()

    def test_taskd_ignores_request_cwd_and_marks_worker_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "job.json").write_text(json.dumps({
                "version": taskgate.PROTOCOL_VERSION,
                "request_id": "req-test",
                "argv": ["mvp", "run", "start"],
                "cwd": str(root / "attacker"),
            }), encoding="utf-8")
            completed = type("Completed", (), {
                "stdout": b"ok", "stderr": b"", "returncode": 0,
            })()
            with patch.object(taskd, "JOB_DIR", root), \
                 patch.object(taskd.subprocess, "run", return_value=completed) as run:
                self.assertEqual(taskd.main(), 0)
            self.assertEqual(run.call_args.kwargs["cwd"], str(taskd.CLI_DIR))
            self.assertEqual(run.call_args.kwargs["env"][taskgate.WORKER_ENV], "1")
            self.assertEqual((root / "done").read_text(encoding="utf-8"), "req-test")

        # run_name is not __main__: this only imports, never runs the task body.
        runpy.run_path(str(paths.CLI_DIR / "mvpcli" / "taskd.py"), run_name="contract_probe")


class StructuralSafetyContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        self.path = self.projects / "fixture.xml"
        self.path.write_bytes(b"<fixture/>")
        self.attached = self.projects / "fixture"
        self.attached.mkdir()
        self.resource = self.attached / "main.py"
        self.resource.write_bytes(b"important_resource = True\r\n")
        for attr, value in (("ROOT", self.root), ("PROJECT_DIR", self.projects),
                            ("BACKUP_DIR", self.root / "backups")):
            patcher = patch.object(paths, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(projectops.guard, "holder_names", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def test_delete_preview_leaves_project_pair_intact(self):
        self.assertEqual(projectops.delete_project("fixture", apply=False), 0)
        self.assertTrue(self.path.exists())
        self.assertTrue(self.resource.exists())
        self.assertFalse(paths.BACKUP_DIR.exists())

    def test_delete_without_force_refuses_and_keeps_resources(self):
        with self.assertRaises(SystemExit):
            projectops.delete_project("fixture", apply=True, force=False)
        self.assertTrue(self.path.exists())
        self.assertTrue(self.resource.exists())

    def test_delete_must_backup_attached_resources(self):
        original = self.resource.read_bytes()
        projectops.delete_project("fixture", apply=True, force=True)
        backups = list(paths.BACKUP_DIR.rglob("main.py"))
        self.assertTrue(backups, "attached resources must be recoverable from backup")
        self.assertEqual(backups[0].read_bytes(), original)

    def test_rename_xml_suffix_keeps_matching_attached_directory(self):
        projectops.rename_project("fixture", "renamed.xml", apply=True)
        self.assertTrue((self.projects / "renamed.xml").is_file())
        self.assertTrue((self.projects / "renamed" / "main.py").is_file())

    def test_slot_batch_dispatches_to_existing_implementation(self):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps([{"op": "slot", "component": "fixture-1",
                                     "from": "input", "as": "copy"}]), encoding="utf-8")
        with patch.object(cli.editops, "slot_add", return_value=0) as add:
            self.assertEqual(mvpops.batch_ops("fixture", str(plan), False, False), 0)
        add.assert_called_once()

    def test_ui_delete_must_preserve_ancestor_panel_and_sibling(self):
        ui = self.root / "fixture.ui"
        ui.write_text('''<ui version="4.0"><class>Form</class>
<widget class="QWidget" name="Form"><layout class="QVBoxLayout" name="layout">
 <item><widget class="QWidget" name="panel">
  <widget class="QLabel" name="target"/>
  <widget class="QLabel" name="sibling"/>
 </widget></item>
</layout></widget><resources/><connections/></ui>''', encoding="utf-8")
        with patch.object(qappops, "_ui_file", return_value=ui), \
             patch.object(qappops, "_assert_closed"), patch.object(qappops, "_backup_ui"):
            qappops.ui_del_widget("fixture", "fixture", "target", True)
        names = {n.get("name") for n in ET.fromstring(ui.read_bytes()).iter("widget")}
        self.assertEqual(names, {"Form", "panel", "sibling"})

    def test_script_constant_update_accepts_crlf(self):
        self.resource.write_bytes(b'camera = "original"\r\n')
        with patch.object(qappops, "_main_py", return_value=self.resource), \
             patch.object(qappops, "_write_py", return_value=0) as writer:
            self.assertEqual(qappops.script_set_var("fixture", "camera", "new", False), 0)
        self.assertIn('camera = "new"\r\n', writer.call_args.args[1])

    def test_delete_nested_project_keeps_sibling_resource_dir(self):
        nested = self.projects / "customer"
        nested.mkdir()
        path = nested / "foo.xml"
        path.write_bytes(b"<fixture/>")
        own = nested / "foo"
        own.mkdir()
        (own / "main.py").write_bytes(b"own")
        other = self.projects / "foo"
        other.mkdir()
        (other / "main.py").write_bytes(b"other")
        projectops.delete_project("customer/foo", apply=True, force=True)
        self.assertFalse(path.exists())
        self.assertFalse(own.exists())
        self.assertTrue((other / "main.py").is_file())
        backups = list(paths.BACKUP_DIR.rglob("main.py"))
        self.assertEqual([b.read_bytes() for b in backups], [b"own"])

    def test_rename_nested_project_keeps_sibling_resource_dir(self):
        nested = self.projects / "customer"
        nested.mkdir()
        src = nested / "foo.xml"
        src.write_bytes(b"<fixture/>")
        own = nested / "foo"
        own.mkdir()
        (own / "main.py").write_bytes(b"own")
        other = self.projects / "renamed"
        other.mkdir()
        (other / "keep.txt").write_bytes(b"keep")
        projectops.rename_project("customer/foo", "renamed", apply=True)
        self.assertFalse(src.exists())
        self.assertTrue((nested / "renamed.xml").is_file())
        self.assertTrue((nested / "renamed" / "main.py").is_file())
        self.assertTrue((other / "keep.txt").is_file())


class AcpJobMetaContracts(unittest.TestCase):
    def test_bridge_stale_snapshot_does_not_drop_startup_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(acpjob, "JOBS_DIR", Path(tmp)):
                job = acpjob.create("train", algo="fixture")
                stale = acpjob.load(job["id"])       # 桥读到父进程补 pid 之前的快照
                acpjob.set_meta(job["id"], pid=4321, log="fixture.log")
                stale["state"] = "running"
                acpjob.save(stale)                  # 桥整份覆盖 job.json
                merged = acpjob.load(job["id"])     # 读取时合并启动元数据
                self.assertEqual(merged["pid"], 4321)
                self.assertEqual(merged["log"], "fixture.log")
                self.assertEqual(merged["state"], "running")


class WriterSafetyContracts(unittest.TestCase):
    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def test_second_bridge_install_keeps_original_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            yaml = root / "ACP_Console.yaml"
            original = b'python_script: ""\r\nother: 1\r\n'
            yaml.write_bytes(original)
            backup = root / "bak" / "ACP_Console.yaml"
            with patch.object(acpops.paths, "ACP_YAML", yaml), \
                 patch.object(acpops, "_BRIDGE", root / "bridge.py"), \
                 patch.object(acpops, "_BACKUP", backup):
                acpops.bridge_install(apply=True)
                first = yaml.read_bytes()
                acpops.bridge_install(apply=True)     # 二次安装不能把中间态当原始态
                self.assertEqual(backup.read_bytes(), original)
                self.assertIn(b"\r\n", first)         # 保留原换行风格
                acpops.bridge_uninstall()
            self.assertEqual(yaml.read_bytes(), original)
            self.assertFalse(backup.exists(), "还原后备份应被消费")

    def test_atomic_write_failure_keeps_original_and_no_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "f.txt"
            p.write_bytes(b"old")
            with patch.object(fsutil.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    fsutil.write_bytes(p, b"new")
            self.assertEqual(p.read_bytes(), b"old")
            self.assertEqual([x.name for x in Path(tmp).iterdir()], ["f.txt"])

    def test_stale_pidless_job_does_not_block_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(acpjob, "JOBS_DIR", Path(tmp)):
                job = acpjob.create("train", algo="fixture")
                job["created_at"] = "2020-01-01T00:00:00"
                acpjob.save(job)
                out = acpops._reconcile(acpjob.load(job["id"]))
                self.assertEqual(out["state"], "lost")
                fresh = acpjob.create("train", algo="fixture")
                self.assertEqual(acpops._reconcile(fresh)["state"], "pending")

    def test_dataset_split_uses_unique_backup_and_reports_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "Project"
            projects.mkdir()
            prj = {"组件管理器": {"检测-1": {"训练集占比": {"val": "80"},
                                            "锁定样本划分": {"val": "false"}}}}
            path = projects / "fixture.prj"
            path.write_bytes(json.dumps(prj).encode("gbk"))
            with patch.object(acpops.paths, "ACP_PRJ_DIR", projects), \
                 patch.object(acpops.paths, "BACKUP_DIR", Path(tmp) / "backups"), \
                 patch.object(acpops, "_BACKUP",
                              Path(tmp) / "backups" / "acp" / "ACP_Console.yaml"):
                acpops.dataset_split("fixture", "检测-1", 70, True, True)
                acpops.dataset_split("fixture", "检测-1", 60, False, True)
            backups = sorted((Path(tmp) / "backups" / "acp").glob("*/fixture.prj"))
            self.assertEqual(len(backups), 2, "同秒两次写入必须各自留备份")
            originals = {json.loads(b.read_bytes().decode("gbk"))
                         ["组件管理器"]["检测-1"]["训练集占比"]["val"] for b in backups}
            self.assertEqual(originals, {"80", "70"})
            saved = json.loads(path.read_bytes().decode("gbk"))
            self.assertEqual(saved["组件管理器"]["检测-1"]["训练集占比"]["val"], "60")

    def test_cfg_with_undecodable_bytes_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "MVP_QApp.cfg"
            cfg.write_bytes(b"<MainConfig><StartProject>\xff\xff</StartProject></MainConfig>")
            with patch.object(paths, "spec",
                              return_value={"label": "qapp", "cfg": cfg}):
                with self.assertRaises(SystemExit):
                    cfgio.set_values("qapp", ["StartProject=x"], apply=False)
            self.assertIn(b"\xff\xff", cfg.read_bytes())

    def test_concurrent_gateway_run_is_refused_by_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "lock").write_text(str(os.getpid()), encoding="utf-8")
            with patch.object(taskgate, "JOB_DIR", Path(tmp)), \
                 patch.object(taskgate, "exists", return_value=True), \
                 patch.object(taskgate, "_pid_alive", return_value=True):
                with self.assertRaises(SystemExit):
                    taskgate.run(["acp", "list"])


class RouteEditContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        self.path = self.projects / "fixture.xml"
        mvp = projectops.mvp
        self.text = mvp.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            '<Component name="组件管理器" type="2">\r\n'
            '<工程界面的组件 type="1">\r\n<Val></Val>\r\n<UILevel>0</UILevel>\r\n'
            '</工程界面的组件>\r\n</Component>\r\n'
            '<Component name="图像检测器-11" type="2">\r\n'
            '<区域位置 type="1">\r\n<Val>(100,100),(200,200)</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</区域位置>\r\n'
            + mvp.slot_node("检测结果发送槽")
            + '</Component>\r\n'
            '<Component name="检测结果综合-4" type="2">\r\n'
            '<区域位置 type="1">\r\n<Val>(400,120),(520,220)</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</区域位置>\r\n'
            + mvp.slot_node("检测结果接收槽位02")
            + '</Component>\r\n'
            '<Component name="槽位连接线" type="2">\r\n'
            '<创建的组件 type="1">\r\n<Val></Val>\r\n<UILevel>0</UILevel>\r\n'
            '</创建的组件>\r\n</Component>\r\n')
        self.path.write_bytes(self.text.encode("utf-8"))
        for attr, value in (("ROOT", self.root), ("PROJECT_DIR", self.projects),
                            ("BACKUP_DIR", self.root / "backups")):
            patcher = patch.object(paths, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(projectops.guard, "holder_names", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def test_create_route_on_slot_without_list(self):
        self.assertEqual(mvpops.route_set(
            "fixture", "图像检测器-11:检测结果发送槽",
            "检测结果综合-4:检测结果接收槽位02", True, create=True), 0)
        mvp = projectops.mvp
        s = projectops.read_text(self.path)
        slot = mvp.child_block(mvp.block(s, "图像检测器-11"), "检测结果发送槽")
        self.assertEqual(mvp.get_prop(slot, "接收槽位列表"),
                         "检测结果综合-4:检测结果接收槽位02;")
        self.assertTrue(projectops.validate_text(s)[0], "写后 VerifyFileLen 必须重算")

    def test_route_without_create_keeps_file_unchanged(self):
        with self.assertRaises(SystemExit):
            mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                             "检测结果综合-4:检测结果接收槽位02", True)
        self.assertEqual(projectops.read_text(self.path), self.text)

    def test_route_line_creates_connection_block(self):
        args = ("fixture", "图像检测器-11:检测结果发送槽",
                "检测结果综合-4:检测结果接收槽位02", True)
        self.assertEqual(mvpops.route_set(*args, create=True, line=True,
                                         line_points=["4,(200,150),(300,150),(300,170),(400,170),"]), 0)
        mvp = projectops.mvp
        s = projectops.read_text(self.path)
        line = mvp.block(s, "槽位连接线-1")
        self.assertEqual(mvp.get_prop(line, "发送槽位"), "图像检测器-11:检测结果发送槽")
        self.assertEqual(mvp.get_prop(line, "接收槽位"), "检测结果综合-4:检测结果接收槽位02")
        self.assertEqual(mvp.get_prop(line, "槽位类型"), "1")
        self.assertEqual(mvp.get_prop(line, "区域位置"), "4,(200,150),(300,150),(300,170),(400,170),")
        factory = mvp.block(s, "槽位连接线")
        self.assertIn("槽位连接线-1;", mvp.get_prop(factory, "创建的组件"))
        # 再跑一遍不应重复建线
        self.assertEqual(mvpops.route_set(*args, create=True, line=True), 0)
        s2 = projectops.read_text(self.path)
        self.assertEqual(s2.count('name="槽位连接线-1"'), 1)

    def test_route_line_requires_verified_points_without_writing(self):
        with self.assertRaises(SystemExit) as cm:
            mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                             "检测结果综合-4:检测结果接收槽位02", True, create=True, line=True)
        self.assertIn("--points", str(cm.exception))
        self.assertEqual(projectops.read_text(self.path), self.text)
        self.assertFalse(paths.BACKUP_DIR.exists())

    def test_route_line_uses_global_unused_number(self):
        s = self.text + '<Component name="工具-1" type="2"></Component>\r\n'
        self.path.write_bytes(projectops.mvp.recalc_verify_len(s).encode("utf-8"))
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                         "检测结果综合-4:检测结果接收槽位02", True, create=True, line=True,
                         line_points=["2,(200,150),(400,150),"])
        self.assertIn('name="槽位连接线-2"', projectops.read_text(self.path))

    def test_route_fanout_draws_every_receiver_and_clear_removes_registration(self):
        mvp = projectops.mvp
        second = mvp.block(self.text, "检测结果综合-4").replace("检测结果综合-4", "检测结果综合-5")
        self.path.write_bytes(mvp.recalc_verify_len(self.text + second).encode("utf-8"))
        endpoints = " 检测结果综合-4:检测结果接收槽位02 ; 检测结果综合-5:检测结果接收槽位02 ;"
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽", endpoints, True,
                         create=True, line=True,
                         line_points=["2,(200,150),(400,150),", "2,(200,160),(400,160),"])
        s = projectops.read_text(self.path)
        lines = [(n, b) for n, b in mvp.components(s) if n.startswith("槽位连接线-")]
        self.assertEqual(len(lines), 2)
        self.assertEqual({mvp.get_prop(b, "接收槽位") for _, b in lines},
                         {"检测结果综合-4:检测结果接收槽位02", "检测结果综合-5:检测结果接收槽位02"})
        self.assertFalse(any(m.startswith("FAIL") for m in projectops.connection_messages(s)))
        before, backups = self.path.read_bytes(), len(list(paths.BACKUP_DIR.iterdir()))
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽", None, False, clear=True)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(list(paths.BACKUP_DIR.iterdir())), backups)
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽", None, True, clear=True)
        s = projectops.read_text(self.path)
        self.assertFalse(any(n.startswith("槽位连接线-") for n, _ in mvp.components(s)))
        self.assertEqual(mvp.get_prop(mvp.block(s, "槽位连接线"), "创建的组件"), "")

    def test_route_replacement_removes_stale_lines_even_without_line_flag(self):
        mvp = projectops.mvp
        second = mvp.block(self.text, "检测结果综合-4").replace("检测结果综合-4", "检测结果综合-5")
        self.path.write_bytes(mvp.recalc_verify_len(self.text + second).encode("utf-8"))
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                         "检测结果综合-4:检测结果接收槽位02", True, create=True, line=True,
                         line_points=["2,(200,150),(400,150),"])
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                         "检测结果综合-5:检测结果接收槽位02", True)
        s = projectops.read_text(self.path)
        self.assertNotIn('name="槽位连接线-1"', s)
        self.assertEqual(mvp.get_prop(mvp.block(s, "槽位连接线"), "创建的组件"), "")
        self.assertTrue(any(m.startswith("FAIL") for m in projectops.connection_messages(s)))

    def test_route_rejects_duplicate_endpoints_and_invalid_points(self):
        endpoint = "检测结果综合-4:检测结果接收槽位02"
        for endpoints, points in ((endpoint + ";" + endpoint, None),
                                  (endpoint, ["2,(200,150),(400,170),"]),
                                  (endpoint, ["3,(200,150),(400,150),"]),
                                  (endpoint, ["2,(200,150),(200,150),"]),
                                  (endpoint, [])):
            with self.subTest(endpoints=endpoints, points=points), self.assertRaises(SystemExit):
                mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽", endpoints, True,
                                 create=True, line=True, line_points=points)
        self.assertEqual(projectops.read_text(self.path), self.text)
        self.assertFalse(paths.BACKUP_DIR.exists())

    def test_route_can_import_only_line_factory(self):
        mvp = projectops.mvp
        (self.projects / "source.xml").write_bytes(self.text.encode("utf-8"))
        s = self.text.replace(mvp.block(self.text, "槽位连接线"), "")
        self.path.write_bytes(mvp.recalc_verify_len(s).encode("utf-8"))
        mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                         "检测结果综合-4:检测结果接收槽位02", True, create=True, line=True,
                         line_points=["2,(200,150),(400,150),"], from_project="source")
        s = projectops.read_text(self.path)
        self.assertEqual(mvp.get_prop(mvp.block(s, "槽位连接线"), "创建的组件"), "槽位连接线-1;")
        self.assertEqual(s.count('name="图像检测器-11"'), 1)

    def test_route_existing_type_conflict_is_not_silently_changed(self):
        args = ("fixture", "图像检测器-11:检测结果发送槽", "检测结果综合-4:检测结果接收槽位02", True)
        mvpops.route_set(*args, create=True, line=True, line_points=["2,(200,150),(400,150),"])
        before = self.path.read_bytes()
        with self.assertRaises(SystemExit):
            mvpops.route_set(*args, line=True, slot_type="2")
        self.assertEqual(self.path.read_bytes(), before)

    def test_nested_slot_property_write(self):
        self.assertEqual(projectops.set_prop(
            "fixture", "图像检测器-11.检测结果发送槽.多线程模式", "true", apply=True), 0)
        mvp = projectops.mvp
        slot = mvp.child_block(mvp.block(projectops.read_text(self.path), "图像检测器-11"),
                               "检测结果发送槽")
        self.assertEqual(mvp.get_prop(slot, "多线程模式"), "true")

    def test_unknown_slot_property_is_rejected(self):
        with self.assertRaises(SystemExit):
            projectops.set_prop("fixture", "图像检测器-11.检测结果发送槽.不存在",
                                "x", apply=True)
        self.assertEqual(projectops.read_text(self.path), self.text)


    def test_route_clear_empties_receiver_list(self):
        self.assertEqual(mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                                          "检测结果综合-4:检测结果接收槽位02", True, create=True), 0)
        self.assertEqual(mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                                          None, True, clear=True), 0)
        mvp = projectops.mvp
        s = projectops.read_text(self.path)
        slot = mvp.child_block(mvp.block(s, "图像检测器-11"), "检测结果发送槽")
        self.assertEqual(mvp.get_prop(slot, "接收槽位列表"), "")

    def test_comp_del_lists_route_and_canvas_refs(self):
        self.assertEqual(mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                                          "检测结果综合-4:检测结果接收槽位02", True,
                                          create=True, line=True,
                                          line_points=["2,(200,150),(400,150),"]), 0)
        before = projectops.read_text(self.path)
        with self.assertRaises(SystemExit) as cm:
            editops.comp_del("fixture", "检测结果综合-4", apply=True)
        msg = str(cm.exception)
        self.assertIn("路由:", msg)
        self.assertIn("画布:", msg)
        self.assertEqual(projectops.read_text(self.path), before, "拒绝时不得改文件")


class BlankProjectContracts(unittest.TestCase):
    def setUp(self):
        holder_patch = patch.object(projectops.guard, "holder_names", return_value=[])
        holder_patch.start()
        self.addCleanup(holder_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        for attr, value in (("ROOT", self.root), ("PROJECT_DIR", self.projects),
                            ("BACKUP_DIR", self.root / "backups")):
            p = patch.object(paths, attr, value)
            p.start()
            self.addCleanup(p.stop)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.addCleanup(self.tmp.cleanup)

    def test_blank_preview_does_not_write(self):
        self.assertEqual(projectops.create_blank("blank_new", apply=False), 0)
        self.assertFalse((self.projects / "blank_new.xml").exists())

    def test_blank_apply_creates_minimal_valid_project(self):
        self.assertEqual(projectops.create_blank("blank_new", apply=True), 0)
        p = self.projects / "blank_new.xml"
        self.assertTrue(p.exists())
        ok, msgs = projectops.validate_file(p)
        self.assertTrue(ok, msgs)
        mvp = projectops.mvp
        s = projectops.read_text(p)
        self.assertEqual([n for n, _b in mvp.components(s)], ["组件管理器"])
        mgr = mvp.block(s, "组件管理器")
        self.assertEqual(mvp.get_prop(mgr, "工程界面的组件"), "")


    def test_comp_add_from_project_copies_factory_and_merges_libs(self):
        projectops.create_blank("blank_new", apply=True)
        mvp = projectops.mvp
        src = (
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
            '<Component name="组件管理器" type="2">\r\n'
            '<已使用的库文件 type="1">\r\n<Val>BasePackage;PowerCV;TCCScript;ExtraLib;</Val>\r\n'
            '<UILevel>0</UILevel>\r\n</已使用的库文件>\r\n'
            '<工程界面的组件 type="1">\r\n<Val></Val>\r\n<UILevel>0</UILevel>\r\n'
            '</工程界面的组件>\r\n</Component>\r\n'
            '<Component name="虚拟相机设备" type="2">\r\n'
            '<创建的组件 type="1">\r\n<Val>虚拟相机设备-1;</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</创建的组件>\r\n</Component>\r\n'
            '<Component name="虚拟相机设备-1" type="2">\r\n'
            '<用户注释 type="1">\r\n<Val>src</Val>\r\n<UILevel>0</UILevel>\r\n</用户注释>\r\n'
            '</Component>\r\n')
        (self.projects / "src.xml").write_bytes(mvp.recalc_verify_len(src).encode("utf-8"))
        self.assertEqual(editops.comp_add("blank_new", "虚拟相机设备", apply=True,
                                          from_project="src"), 0)
        p = self.projects / "blank_new.xml"
        s = projectops.read_text(p)
        names = [n for n, _b in mvp.components(s)]
        self.assertIn("虚拟相机设备", names)
        self.assertIn("虚拟相机设备-1", names)
        mgr = mvp.block(s, "组件管理器")
        self.assertEqual(mvp.get_prop(mgr, "工程界面的组件"), "虚拟相机设备-1;")
        self.assertEqual(mvp.get_prop(mvp.block(s, "虚拟相机设备"), "创建的组件"),
                         "虚拟相机设备-1;")
        self.assertIn("ExtraLib", mvp.get_prop(mgr, "已使用的库文件"))
        ok, msgs = projectops.validate_file(p)
        self.assertTrue(ok, msgs)


class WebApiSetContracts(unittest.TestCase):
    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def _set(self, body: str, status: int = 200, readback=None) -> int:
        calls = [(status, body, "text/plain")]
        if readback is not None:
            calls.append((200, {"attrVals": readback}, "application/json"))
        with patch.object(attrops, "_need_url", return_value="http://127.0.0.1:1/mvp/"), \
             patch.object(attrops, "_post", side_effect=calls):
            return attrops.set_attrs(None, ["组件.属性=1"])

    def test_ok_body_counts_as_success(self):
        self.assertEqual(self._set("OK", readback=["1"]), 0)
        self.assertEqual(self._set(" ok \n", readback=["1.000"]), 0)

    def test_http_200_with_rejection_body_is_failure(self):
        with self.assertRaises(SystemExit) as cm:
            self._set("拒绝: 属性不存在")
        self.assertIn("属性不存在", str(cm.exception))

    def test_empty_body_is_not_success(self):
        with self.assertRaises(SystemExit):
            self._set("")

    def test_ok_but_readback_mismatch_is_failure(self):
        with self.assertRaises(SystemExit) as cm:
            self._set("OK", readback=["2"])
        self.assertIn("读回", str(cm.exception))

    def test_ok_without_readback_value_is_failure(self):
        with self.assertRaises(SystemExit):
            self._set("OK", readback=[])


class CliGapContracts(unittest.TestCase):
    """实测报告 B4 / G3 / G4 / G5 / G7 的回归。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "Project"
        self.projects.mkdir()
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def _write(self, body: str) -> None:
        text = projectops.mvp.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n' + body)
        (self.projects / "fixture.xml").write_bytes(text.encode("utf-8"))
        for attr, value in (("ROOT", self.root), ("PROJECT_DIR", self.projects),
                            ("BACKUP_DIR", self.root / "backups")):
            patcher = patch.object(paths, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(projectops.guard, "holder_names", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_status_query_is_zero_unless_check(self):
        d = {"running": False, "label": "x", "pids": [], "exe": "e", "exe_exists": True}
        with patch.object(cli.procs, "status", return_value=d):
            self.assertEqual(cli._do_status(cli.argparse.Namespace(
                app="qapp", json=False, check=False)), 0)
            self.assertEqual(cli._do_status(cli.argparse.Namespace(
                app="qapp", json=False, check=True)), 1)

    def test_tool_move_reorders_list(self):
        self._write(
            '<Component name="图像检测器-11" type="2">\r\n'
            '<图像处理对象列表 type="1">\r\n<Val>A;B;C;</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</图像处理对象列表>\r\n</Component>\r\n'
            '<Component name="A" type="2">\r\n</Component>\r\n'
            '<Component name="B" type="2">\r\n</Component>\r\n'
            '<Component name="C" type="2">\r\n</Component>\r\n')
        self.assertEqual(mvpops.tool_move("fixture", "图像检测器-11", "A", "last", True), 0)
        mvp = projectops.mvp
        blk = mvp.block(projectops.read_text(self.projects / "fixture.xml"), "图像检测器-11")
        self.assertEqual(mvp.get_prop(blk, "图像处理对象列表"), "B;C;A;")

    def test_project_attr_pairs_include_tools(self):
        self._write(
            '<Component name="C语言脚本对象-16" type="2">\r\n'
            '<组件源代码文件 type="1">\r\n<Val>demo.c</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</组件源代码文件>\r\n'
            '<工具列表 type="1">\r\n<Val>A;</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</工具列表>\r\n</Component>\r\n'
            '<Component name="A" type="2">\r\n'
            '<边距 type="1">\r\n<Val>12</Val>\r\n<UILevel>0</UILevel>\r\n</边距>\r\n'
            '</Component>\r\n')
        pairs, owner = mvpops._script_attr_pairs("fixture", Path("demo.c"))
        self.assertEqual(owner, "C语言脚本对象-16")
        self.assertIn("C语言脚本对象-16.工具列表=A;", pairs)
        self.assertIn("A.边距=12", pairs)

    def test_link_check_flags_input_slot_count_mismatch(self):
        mvp = projectops.mvp
        self._write(
            '<Component name="检测结果综合-4" type="2">\r\n'
            '<输入槽位个数 type="1">\r\n<Val>1</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</输入槽位个数>\r\n'
            + mvp.slot_node("检测结果接收槽位0") + mvp.slot_node("检测结果接收槽位02")
            + '</Component>\r\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mvpops.link_check("fixture"), 0)
        self.assertIn("输入槽位个数=1", buf.getvalue())
        self.assertIn("2 个", buf.getvalue())

    def test_region_formatter_shows_segment_geometry(self):
        self.assertIn("起点(78,354)", mvpops._fmt_region("有向线段", "(78,354),(78,-24),20"))
        self.assertIn("线宽 20", mvpops._fmt_region("有向线段", "(78,354),(78,-24),20"))

    def test_link_check_flags_missing_slot_name(self):
        self._write(
            '<Component name="图像检测器-11" type="2">\r\n'
            '<Component name="检测结果发送槽" type="2">\r\n</Component>\r\n'
            '</Component>\r\n'
            '<Component name="槽位连接线-28" type="2">\r\n'
            '<发送槽位 type="1">\r\n<Val>图像检测器-11:不存在的槽位</Val>\r\n'
            '<UILevel>0</UILevel>\r\n</发送槽位>\r\n'
            '<接收槽位 type="1">\r\n<Val>图像检测器-11:检测结果发送槽</Val>\r\n'
            '<UILevel>0</UILevel>\r\n</接收槽位>\r\n'
            '<槽位类型 type="1">\r\n<Val>1</Val>\r\n<UILevel>0</UILevel>\r\n</槽位类型>\r\n'
            '</Component>\r\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mvpops.link_check("fixture")
        self.assertEqual(rc, 4)
        self.assertIn("不存在的槽位", buf.getvalue())

    def test_route_set_rejects_unknown_receiver_slot(self):
        self._write(
            '<Component name="图像检测器-11" type="2">\r\n'
            '<Component name="检测结果发送槽" type="2">\r\n</Component>\r\n'
            '</Component>\r\n'
            '<Component name="检测结果综合-4" type="2">\r\n'
            '<Component name="检测结果接收槽位0" type="2">\r\n</Component>\r\n'
            '</Component>\r\n')
        before = projectops.read_text(self.projects / "fixture.xml")
        with self.assertRaises(SystemExit) as cm:
            mvpops.route_set("fixture", "图像检测器-11:检测结果发送槽",
                             "检测结果综合-4:拼错的槽位", True, create=True)
        self.assertIn("没有槽位", str(cm.exception))
        self.assertEqual(projectops.read_text(self.projects / "fixture.xml"), before)

    def test_comp_info_shows_slot_props(self):
        mvp = projectops.mvp
        self._write(
            '<Component name="检测结果综合-4" type="2">\r\n'
            '<输入槽位个数 type="1">\r\n<Val>1</Val>\r\n<UILevel>0</UILevel>\r\n'
            '</输入槽位个数>\r\n'
            + mvp.slot_node("检测结果接收槽位0")
            + '</Component>\r\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mvpops.comp_info("fixture", "检测结果综合-4"), 0)
        out = buf.getvalue()
        self.assertIn("槽位 检测结果接收槽位0", out)
        self.assertIn("接收FIFO深度", out)
        self.assertIn("用户注释", out)


class StatePhaseContracts(unittest.TestCase):
    def test_project_name_accepts_title_without_xml_suffix(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        proj = Path(tmp.name)
        (proj / "真机自检.xml").write_text("x", encoding="utf-8")
        fake = type("P", (), {"pid": 1})()
        with patch.object(paths, "PROJECT_DIR", proj), \
                patch.object(procs, "running", return_value=[fake]), \
                patch.object(procs, "titles_of", return_value=["MVPlatform - 真机自检"]):
            self.assertEqual(stateops._project_name(), "真机自检")

    def test_project_name_ignores_unknown_title_suffix(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = type("P", (), {"pid": 1})()
        with patch.object(paths, "PROJECT_DIR", Path(tmp.name)), \
                patch.object(procs, "running", return_value=[fake]), \
                patch.object(procs, "titles_of", return_value=["MVPlatform - 不存在"]):
            self.assertIsNone(stateops._project_name())


if __name__ == "__main__":
    unittest.main()
