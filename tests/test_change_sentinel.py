"""External-change sentinel: baseline, snapshots, diff, grace and CLI contracts."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import change_sentinel as sentinel
from vision_cli import cli, command_registry as registry
from vision_cli import history_store as hs
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError

PROJECT = "Demo"


def _xml_text(threshold: str = "128") -> str:
    return (
        "<VerifyFileLen>0000000000000000</VerifyFileLen>\n"
        '<Component name="组件管理器" type="2">\n'
        '<产品型号 type="1">\n<Val>VS300</Val>\n<UILevel>0</UILevel>\n</产品型号>\n'
        "</Component>\n"
        '<Component name="图像检测器-1" type="2">\n'
        '<二值阈值 type="1">\n<Val>' + threshold + "</Val>\n<UILevel>0</UILevel>\n"
        "</二值阈值>\n"
        "</Component>\n"
    )


def _make_workspace(root: Path) -> tuple[RuntimeConfig, Path, Path]:
    project_dir = root / "projects"
    companion = project_dir / PROJECT
    companion.mkdir(parents=True)
    xml_path = project_dir / f"{PROJECT}.xml"
    xml_path.write_text(_xml_text(), encoding="utf-8")
    script = companion / "u1.c"
    script.write_text("int x = 1;\n", encoding="utf-8")
    cfg = RuntimeConfig.load(
        bin_dir=root / "bin",
        project_dir=project_dir,
        state_dir=root / "state",
    )
    return cfg, xml_path, script


class ChangeSentinelTests(unittest.TestCase):
    def test_baseline_init_then_no_change_produces_no_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, _xml, _script = _make_workspace(Path(td))

            first = sentinel.scan_once(cfg, PROJECT)
            self.assertTrue(first["initialized_baseline"])
            self.assertEqual(first["changed_count"], 0)
            self.assertIsNone(first["event_id"])
            baseline = Path(first["baseline_dir"])
            self.assertTrue((baseline / f"{PROJECT}.xml").is_file())
            self.assertTrue((baseline / PROJECT / "u1.c").is_file())
            self.assertTrue(Path(first["state_file"]).is_file())

            second = sentinel.scan_once(cfg, PROJECT)
            self.assertFalse(second["initialized_baseline"])
            self.assertEqual(second["detected_count"], 0)
            self.assertEqual(
                hs.query_events(cfg, project=PROJECT, op="external.change", limit=10),
                [],
            )

    def test_xml_parameter_change_creates_event_snapshots_and_param_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, xml_path, _script = _make_workspace(Path(td))
            sentinel.scan_once(cfg, PROJECT)

            xml_path.write_text(_xml_text("200"), encoding="utf-8")
            result = sentinel.scan_once(cfg, PROJECT)

            self.assertEqual(result["changed_count"], 1)
            self.assertEqual(result["changed_files"], [f"{PROJECT}.xml"])
            self.assertIsNotNone(result["event_id"])
            snapshot = Path(result["snapshot_dir"])
            self.assertTrue((snapshot / "before" / f"{PROJECT}.xml").is_file())
            self.assertTrue((snapshot / "after" / f"{PROJECT}.xml").is_file())
            patch = (snapshot / "diff.patch").read_text(encoding="utf-8")
            self.assertIn("-<Val>128</Val>", patch)
            self.assertIn("+<Val>200</Val>", patch)
            self.assertTrue((snapshot / "meta.json").is_file())

            self.assertIn(
                {
                    "component": "图像检测器-1",
                    "attribute": "二值阈值",
                    "before": "128",
                    "after": "200",
                },
                result["parameter_diff"],
            )

            events = hs.query_events(cfg, project=PROJECT, op="external.change", limit=10)
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertTrue(event["mutating"])
            self.assertTrue(event["external"])
            self.assertEqual(event["dispatch"], "watch")
            self.assertEqual(event["source"], "external_mvplatform")
            self.assertEqual(event["snapshot_dir"], str(snapshot))
            self.assertEqual(event["changed_files"], [f"{PROJECT}.xml"])
            self.assertTrue(event["parameter_diff"])
            self.assertEqual(event["extra"]["source"], "external_mvplatform")
            self.assertEqual(event["extra"]["snapshot_dir"], str(snapshot))
            self.assertTrue(event["extra"]["parameter_diff"])
            self.assertEqual(
                event["extra"]["files"][0]["path"], f"{PROJECT}.xml"
            )

            # History list/show remain queryable for the new event.
            from vision_cli.domains import history as hist_dom

            listing = hist_dom.history_list(cfg, project=PROJECT, limit=10)
            self.assertTrue(any(row["event_id"] == event["event_id"] for row in listing.data["events"]))
            shown = hist_dom.history_show(cfg, event["event_id"])
            self.assertEqual(shown.data["event"]["op"], "external.change")

    def test_companion_c_change_creates_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, _xml, script = _make_workspace(Path(td))
            sentinel.scan_once(cfg, PROJECT)

            script.write_text("int x = 2;\n", encoding="utf-8")
            result = sentinel.scan_once(cfg, PROJECT)

            self.assertEqual(result["changed_files"], [f"{PROJECT}/u1.c"])
            patch = Path(result["diff_patch"]).read_text(encoding="utf-8")
            self.assertIn("-int x = 1;", patch)
            self.assertIn("+int x = 2;", patch)
            self.assertTrue(
                (Path(result["snapshot_dir"]) / "after" / PROJECT / "u1.c").is_file()
            )
            self.assertEqual(result["parameter_diff"], [])
            events = hs.query_events(cfg, project=PROJECT, op="external.change", limit=10)
            self.assertEqual(len(events), 1)

    def test_vcli_grace_window_suppresses_external_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, xml_path, _script = _make_workspace(Path(td))
            sentinel.scan_once(cfg, PROJECT)

            recent = hs.record_event(
                cfg,
                op="comp.set",
                dispatch="local",
                returncode=0,
                data={"project": PROJECT, "effect_tier": "applied_to_disk", "applied": True},
            )
            self.assertIsNotNone(recent)
            xml_path.write_text(_xml_text("201"), encoding="utf-8")

            result = sentinel.scan_once(cfg, PROJECT, grace_seconds=5.0)
            self.assertEqual(result["detected_count"], 1)
            self.assertEqual(result["changed_count"], 0)
            self.assertIsNone(result["event_id"])
            self.assertEqual(result["suppressed"][0]["reason"], "vcli_grace")
            self.assertEqual(
                hs.query_events(cfg, project=PROJECT, op="external.change", limit=10),
                [],
            )

            # Baseline was silently advanced.
            self.assertEqual(sentinel.scan_once(cfg, PROJECT)["detected_count"], 0)

    def test_expected_marker_suppresses_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, xml_path, _script = _make_workspace(Path(td))
            sentinel.scan_once(cfg, PROJECT)

            xml_path.write_text(_xml_text("202"), encoding="utf-8")
            marked = sentinel.mark_expected(
                cfg, PROJECT, paths=[f"{PROJECT}.xml"], ttl_seconds=60.0
            )
            self.assertEqual(marked["marked_paths"], [f"{PROJECT}.xml"])

            result = sentinel.scan_once(cfg, PROJECT, grace_seconds=0.0)
            self.assertEqual(result["changed_count"], 0)
            self.assertEqual(result["suppressed"][0]["reason"], "expected_marker")
            self.assertEqual(
                hs.query_events(cfg, project=PROJECT, op="external.change", limit=10),
                [],
            )

    def test_symlinks_are_skipped_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg, _xml, _script = _make_workspace(root)
            outside = root / "outside.c"
            outside.write_text("int outside = 1;\n", encoding="utf-8")
            link = root / "projects" / PROJECT / "linked.c"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("当前环境不允许创建符号链接")

            result = sentinel.scan_once(cfg, PROJECT)
            self.assertTrue(any("符号链接" in warning for warning in result["warnings"]))
            self.assertNotIn(f"{PROJECT}/linked.c", result["files"])

            outside.write_text("int outside = 2;\n", encoding="utf-8")
            again = sentinel.scan_once(cfg, PROJECT)
            self.assertEqual(again["detected_count"], 0)

    def test_path_safety_rejects_traversal_and_drive_paths(self) -> None:
        self.assertEqual(sentinel.safe_rel(f"{PROJECT}/u1.c"), f"{PROJECT}/u1.c")
        with self.assertRaises(UsageError):
            sentinel.safe_rel("../evil.c")
        with self.assertRaises(UsageError):
            sentinel.safe_rel("C:/evil.c")
        with self.assertRaises(UsageError):
            sentinel.safe_rel("")
        with self.assertRaises(UsageError):
            sentinel.normalize_extensions(",,")

    def test_cli_status_scan_and_run_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg, xml_path, _script = _make_workspace(Path(td))
            base = [
                "--bin-dir", str(cfg.bin_dir),
                "--project-dir", str(cfg.project_dir),
                "--state-dir", str(cfg.state_dir),
            ]

            def invoke(*args: str) -> tuple[int, dict]:
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    rc = cli.main([*base, *args, "--min-json"])
                return rc, json.loads(output.getvalue().strip())

            registry.validate_parser_registry(cli.build_parser())
            spec = registry.get_command_spec("watch.scan")
            self.assertTrue(spec.mutating)
            self.assertEqual(spec.effect_tier, "applied_to_disk")
            self.assertFalse(spec.supports_apply)

            with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                rc, env = invoke("watch", "status", PROJECT)
                self.assertEqual(rc, 0, env)
                self.assertFalse(env["data"]["initialized"])

                rc, env = invoke("watch", "scan", PROJECT)
                self.assertEqual(rc, 0, env)
                self.assertTrue(env["data"]["initialized_baseline"])

                xml_path.write_text(_xml_text("203"), encoding="utf-8")
                rc, env = invoke("watch", "scan", PROJECT)
                self.assertEqual(rc, 0, env)
                self.assertEqual(env["data"]["changed_count"], 1)

                rc, env = invoke("watch", "run", PROJECT, "--once")
                self.assertEqual(rc, 0, env)
                self.assertEqual(env["data"]["scan_count"], 1)
                self.assertEqual(env["data"]["stopped_by"], "once")

                rc, env = invoke("watch", "status", PROJECT)
                self.assertEqual(rc, 0, env)
                self.assertTrue(env["data"]["initialized"])
                self.assertTrue(env["data"]["recent_events"])


if __name__ == "__main__":
    unittest.main()
