"""Read-only project acceptance gate tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vision_cli import workspace as workspace_core
from vision_cli import xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult
from vision_cli.domains import project as project_dom


class ProjectAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "bin", project_dir=root / "projects", state_dir=root / "state"
        )
        self.cfg.project_dir.mkdir(parents=True)

    @staticmethod
    def static_result(ok: bool = True) -> CommandResult:
        return CommandResult(
            data={"ok": ok, "structure_ok": ok, "resources_ready": ok},
            text="static",
            returncode=0 if ok else 4,
        )

    def test_static_only_is_read_only_and_not_deployable(self) -> None:
        with patch.object(project_dom, "project_validate", return_value=self.static_result(True)) as validate:
            result = project_dom.project_acceptance(self.cfg, "Locator01")
        validate.assert_called_once_with(self.cfg, "Locator01", strict=False, with_resources=True, workspace=None)
        self.assertTrue(result.data["ok"])
        self.assertFalse(result.data["deployable"])
        self.assertTrue(result.data["read_only"])
        self.assertFalse(result.data["started_host"])
        self.assertIsNone(result.data["stages"]["runtime"]["ok"])

    def test_static_failure_blocks_acceptance(self) -> None:
        with patch.object(project_dom, "project_validate", return_value=self.static_result(False)):
            result = project_dom.project_acceptance(self.cfg, "Locator01")
        self.assertFalse(result.data["ok"])
        self.assertFalse(result.data["deployable"])
        self.assertIn({"stage": "static", "code": "PROJECT_INVALID"}, result.data["errors"])
        self.assertEqual(4, result.returncode)

    def test_workspace_verify_failure_is_reported(self) -> None:
        with (
            patch.object(project_dom, "project_validate", return_value=self.static_result(True)),
            patch(
                "vision_cli.workspace.verify_workspace",
                return_value={"ok": False, "errors": [{"code": "hash_mismatch"}]},
            ) as verify,
        ):
            result = project_dom.project_acceptance(self.cfg, "Locator01", workspace="workspace-root")
        verify.assert_called_once_with("workspace-root", apply=False)
        self.assertFalse(result.data["ok"])
        self.assertFalse(result.data["deployable"])
        self.assertEqual("WORKSPACE_INVALID", result.data["errors"][0]["code"])

    def test_live_success_is_deployable_without_starting_or_stopping(self) -> None:
        host_state = CommandResult(
            data={
                "running": True,
                "native_online": True,
                "webapi_online": False,
                "transport": "native_18066",
            },
            text="running",
        )
        with (
            patch.object(project_dom, "project_validate", return_value=self.static_result(True)),
            patch("vision_cli.domains.host.host_state", return_value=host_state) as state,
            patch("vision_cli.domains.host.host_start") as start,
            patch("vision_cli.domains.host.host_stop") as stop,
        ):
            result = project_dom.project_acceptance(self.cfg, "Locator01", live=True)
        state.assert_called_once_with(self.cfg, target="mvp")
        start.assert_not_called()
        stop.assert_not_called()
        self.assertTrue(result.data["ok"])
        self.assertTrue(result.data["deployable"])
        self.assertTrue(result.data["stages"]["runtime"]["ok"])

    def test_live_host_not_ready_is_not_deployable(self) -> None:
        host_state = CommandResult(
            data={"running": False, "native_online": False, "webapi_online": False},
            text="offline",
        )
        with (
            patch.object(project_dom, "project_validate", return_value=self.static_result(True)),
            patch("vision_cli.domains.host.host_state", return_value=host_state),
        ):
            result = project_dom.project_acceptance(self.cfg, "Locator01", live=True)
        self.assertFalse(result.data["ok"])
        self.assertFalse(result.data["deployable"])
        self.assertEqual("RUNTIME_NOT_READY", result.data["errors"][0]["code"])

    @staticmethod
    def write(path: Path, raw: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    @staticmethod
    def component(name: str, props: dict[str, str]) -> str:
        body = "".join(
            f'<{key} type="1"><Val>{xs.xml_escape_text(value)}</Val></{key}>\r\n'
            for key, value in props.items()
        )
        return f'<Component name="{name}" type="2">\r\n{body}</Component>\r\n'

    def assembled(self, extra_components: str = "") -> tuple[Path, Path]:
        root = Path(self.tmp.name)
        source = root / "split"
        target = root / "assembled"
        # A real isolated XML and manifest, with no dependency on bin_win64.
        manager = xs._BLANK_MANAGER.replace("BasePackage;PowerCV;TCCScript;", "WorkspaceOnly.dll;WebApi;")
        manager = manager.replace("<Val>d:/</Val>", "<Val>.</Val>")
        text = xs.recalc_verify_len(
            '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n' + manager + extra_components
        )
        self.write(source / "project/Project/Isolated.xml", text.encode("utf-8"))
        self.write(source / "dependencies/Com_dll/WorkspaceOnly.dll", b"inert DLL fixture")
        manifest = workspace_core.build_workspace_manifest(source)
        created = workspace_core.create_workspace(manifest, target, apply=True)
        self.assertTrue(created["ok"], created)
        return target, target / "Project/Isolated.xml"

    def snapshot(self) -> dict[str, tuple[bytes, int]]:
        root = Path(self.tmp.name)
        return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in root.rglob("*") if p.is_file()}

    def test_workspace_static_resources_are_visible_without_writes_or_host_calls(self) -> None:
        workspace, xml = self.assembled()
        before = self.snapshot()
        with (
            patch("vision_cli.domains.host.host_state") as state,
            patch("vision_cli.domains.host.host_start") as start,
            patch("vision_cli.domains.host.host_stop") as stop,
        ):
            legacy = project_dom.project_validate(self.cfg, str(xml), strict=True, with_resources=True)
            validated = project_dom.project_validate(
                self.cfg, str(xml), strict=True, with_resources=True, workspace=workspace,
            )
            result = project_dom.project_acceptance(self.cfg, str(xml), workspace=str(workspace), strict=True)
        self.assertFalse(legacy.data["resources_ready"])
        self.assertTrue(validated.data["ok"], validated.data)
        self.assertTrue(result.data["ok"], result.data)
        self.assertEqual(str(xml), result.data["stages"]["static"]["result"]["path"])
        self.assertEqual([], result.data["stages"]["static"]["result"]["missing_resources"])
        self.assertTrue(result.data["stages"]["workspace"]["ok"])
        self.assertFalse(result.data["deployable"])
        self.assertTrue(result.data["read_only"])
        self.assertFalse(result.data["started_host"])
        state.assert_not_called()
        start.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.cfg.state_dir.exists())

    def test_workspace_does_not_fall_back_to_machine_dlls(self) -> None:
        workspace, xml = self.assembled()
        (workspace / "Com_dll/WorkspaceOnly.dll").unlink()
        self.write(self.cfg.com_dll_dir / "WorkspaceOnly.dll", b"machine-only dependency")
        legacy = project_dom.project_validate(self.cfg, str(xml), with_resources=True)
        result = project_dom.project_validate(self.cfg, str(xml), with_resources=True, workspace=workspace)
        self.assertTrue(legacy.data["resources_ready"])
        self.assertFalse(result.data["resources_ready"])
        self.assertEqual(4, result.returncode)
        self.assertTrue(any("WorkspaceOnly.dll" in item for item in result.data["missing_resources"]))

    def test_relative_images_and_files_use_workspace_with_companion_precedence(self) -> None:
        workspace, xml = self.assembled()
        comps = {
            "虚拟相机设备-1": self.component("虚拟相机设备-1", {"图像文件夹路径": "images"}),
            "资源组件-2": self.component("资源组件-2", {
                "组件源代码文件": "worker.c", "组件描述文件": "schema.desc", "配置规则描述文件": "rules.cfg",
            }),
        }
        self.write(workspace / "images/frame.png", b"image fixture")
        self.write(xml.with_suffix("") / "worker.c", b"companion first")
        self.write(workspace / "worker.c", b"root second")
        self.write(workspace / "Com_dll/worker.c", b"Com_dll third")
        self.write(workspace / "schema.desc", b"root description")
        self.write(workspace / "Com_dll/rules.cfg", b"plugin rule")
        ok, entries = project_dom._inspect_resource_entries(self.cfg, xml, comps, workspace=workspace)
        self.assertTrue(ok, entries)
        resolved = {e["property"]: Path(e["path"]) for e in entries}
        self.assertEqual(workspace / "images", resolved["图像文件夹路径"])
        self.assertEqual(xml.with_suffix("") / "worker.c", resolved["组件源代码文件"])
        self.assertEqual(workspace / "schema.desc", resolved["组件描述文件"])
        self.assertEqual(workspace / "Com_dll/rules.cfg", resolved["配置规则描述文件"])
        # Without an explicit workspace, the existing companion/config lookup remains.
        legacy_ok, legacy_entries = project_dom._inspect_resource_entries(self.cfg, xml, comps)
        self.assertFalse(legacy_ok)
        self.assertEqual("ok", next(e for e in legacy_entries if e["property"] == "组件源代码文件")["status"])

    def test_machine_binding_reports_full_path_and_property_name(self) -> None:
        block = (
            '<Component name="虚拟相机设备-3" type="2">\r\n'
            '<图像文件夹路径 type="1">\r\n<Val>D:\\vision_work\\bin_win64\\项目\\test</Val></图像文件夹路径>\r\n'
            '<图像存储根目录 type="1">\r\n<Val>d:\\</Val></图像存储根目录>\r\n'
            '</Component>\r\n'
        )
        result = project_dom.scan_machine_bindings(
            self.cfg, Path("Locator01.xml"), block, {"虚拟相机设备-3": block}
        )
        by_value = {item["value"]: item for item in result["findings"]}
        image_dir = by_value["D:\\vision_work\\bin_win64\\项目\\test"]
        root = by_value["d:\\"]
        self.assertEqual("图像文件夹路径", image_dir["property"])
        self.assertEqual("虚拟相机设备-3", image_dir["component"])
        self.assertEqual("blocking", image_dir["status"])
        self.assertEqual("图像存储根目录", root["property"])
        self.assertEqual("migration-required", root["status"])

    def test_existing_external_absolute_path_still_requires_migration(self) -> None:
        external = Path(self.tmp.name) / "external/schema.desc"
        self.write(external, b"external resource")
        block = self.component("资源组件-1", {"组件描述文件": str(external)})
        workspace, xml = self.assembled(block)
        before = self.snapshot()
        result = project_dom.project_acceptance(self.cfg, str(xml), workspace=str(workspace), strict=True)
        static = result.data["stages"]["static"]["result"]
        self.assertTrue(static["ok"], static)
        self.assertTrue(static["resources_ready"])
        self.assertFalse(static["migration"]["migration_ready"])
        self.assertFalse(result.data["ok"])
        self.assertIn("MACHINE_PATHS_REQUIRE_MIGRATION", [e["code"] for e in result.data["errors"]])
        comps = xs.top_component_map(xs.read_text(xml))
        _, entries = project_dom._inspect_resource_entries(self.cfg, xml, comps, workspace=workspace)
        self.assertEqual(str(external), next(e for e in entries if e["kind"] == "description")["path"])
        self.assertEqual(before, self.snapshot())

    def test_missing_absolute_path_is_not_rebased_to_workspace(self) -> None:
        workspace, xml = self.assembled()
        missing = Path(self.tmp.name) / "external/missing.desc"
        self.write(workspace / "Com_dll/missing.desc", b"same basename, different resource")
        comps = {"资源组件-1": self.component("资源组件-1", {"组件描述文件": str(missing)})}
        ok, entries = project_dom._inspect_resource_entries(self.cfg, xml, comps, workspace=workspace)
        self.assertFalse(ok)
        self.assertEqual(str(missing), entries[0]["path"])
        self.assertEqual("required-missing", entries[0]["status"])

    def test_workspace_static_context_does_not_change_live_config(self) -> None:
        workspace, xml = self.assembled()
        host_state = CommandResult(data={"running": True, "native_online": True}, text="running")
        with (
            patch("vision_cli.domains.host.host_state", return_value=host_state) as state,
            patch("vision_cli.domains.host.host_start") as start,
            patch("vision_cli.domains.host.host_stop") as stop,
        ):
            result = project_dom.project_acceptance(self.cfg, str(xml), workspace=str(workspace), live=True)
        self.assertTrue(result.data["deployable"], result.data)
        state.assert_called_once_with(self.cfg, target="mvp")
        start.assert_not_called()
        stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
