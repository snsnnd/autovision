"""Workspace link-mode contracts; all files and links live in temporary dirs."""

from __future__ import annotations

import errno
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_cli import tuning_isolated, workspace as ws
from vision_cli.config import RuntimeConfig
from vision_cli.envelope import CommandResult
from vision_cli.errors import UsageError

ALL_CATEGORIES = ("project", "dependencies", "machine_config", "unknown")


class LinkModeFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        for category in ALL_CATEGORIES:
            (self.source / category).mkdir(parents=True)
        (self.source / "project" / "Project").mkdir()
        self.project_xml = self.source / "project" / "Project" / "中文.xml"
        self.project_xml.write_bytes(b"<project>unchanged</project>\r\n")
        self.project_companion = self.source / "project" / "Project" / "相机标定.roi"
        self.project_companion.write_bytes(b"roi-companion\x00\x01")
        self.dependency = self.source / "dependencies" / "Big.dll"
        self.dependency.write_bytes(bytes(range(256)) * 4096)
        self.machine_config = self.source / "machine_config" / "MVPlatform.cfg"
        self.machine_config.write_bytes(b"[runtime]\r\narch=x64\r\n")
        self.unknown = self.source / "unknown" / "vendor.dat"
        self.unknown.write_bytes(b"unknown-but-read-only" * 64)
        self.link_paths = [self.dependency, self.machine_config, self.unknown]
        self.project_paths = [self.project_xml, self.project_companion]
        self.supports_links = self._probe_links()

    def _probe_links(self) -> bool:
        probe = self.root / "probe"
        probe.mkdir()
        first, second = probe / "a", probe / "b"
        first.write_bytes(b"probe")
        try:
            os.link(first, second)
        except (OSError, NotImplementedError):
            return False
        return os.path.samefile(first, second)

    def manifest(self, **kwargs):
        kwargs.setdefault("categories", ALL_CATEGORIES)
        return ws.build_workspace_manifest(self.source, **kwargs)

    def actions(self, payload) -> dict[str, str]:
        return {item["path"]: item["action"] for item in payload["files"]}


class HardlinkModeTests(LinkModeFixture):
    def test_hardlink_mode_links_safe_categories_and_copies_project_files(self):
        manifest = self.manifest(link_mode="hardlink")
        self.assertEqual(manifest["link_mode"], "hardlink")
        plan = ws.plan_workspace(manifest, self.target)
        self.assertEqual(plan["link_mode"], "hardlink")
        if not self.supports_links:
            self.skipTest("filesystem does not support hardlinks")
        self.assertEqual(self.actions(plan)["Big.dll"], "hardlink")

        created = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(created["ok"], created)
        self.assertTrue(created["verification"]["ok"])
        self.assertEqual(created["link_mode"], "hardlink")

        source_paths = {
            "Big.dll": self.dependency,
            "MVPlatform.cfg": self.machine_config,
            "vendor.dat": self.unknown,
            "Project/中文.xml": self.project_xml,
            "Project/相机标定.roi": self.project_companion,
        }
        for relative in ("Big.dll", "MVPlatform.cfg", "vendor.dat"):
            self.assertIn(relative, created["hardlinked"])
            self.assertEqual(created["actions"][relative], "hardlink")
            self.assertTrue(os.path.samefile(source_paths[relative], self.target / relative))
        for relative in ("Project/中文.xml", "Project/相机标定.roi"):
            self.assertIn(relative, created["copied"])
            self.assertEqual(created["actions"][relative], "copy")
            self.assertFalse(os.path.samefile(source_paths[relative], self.target / relative))
        self.assertEqual(created["totals"]["hardlink_count"], 3)
        self.assertEqual(created["totals"]["copy_count"], 2)
        self.assertGreater(created["totals"]["hardlink_size"], 1024 * 1024)
        self.assertGreater(created["totals"]["copy_size"], 0)
        self.assertEqual(created["fallbacks"], [])

    def test_link_failure_falls_back_to_copy_per_file(self):
        manifest = self.manifest(link_mode="hardlink")

        def cross_device(*_args, **_kwargs):
            raise OSError(errno.EXDEV, "Cross-device link")

        with mock.patch.object(ws.os, "link", side_effect=cross_device):
            created = ws.create_workspace(manifest, self.target, apply=True)

        self.assertTrue(created["ok"], created)
        self.assertEqual(created["hardlinked"], [])
        self.assertEqual(
            set(created["copied"]),
            {"Big.dll", "MVPlatform.cfg", "vendor.dat",
             "Project/中文.xml", "Project/相机标定.roi"},
        )
        self.assertEqual(len(created["fallbacks"]), 3)
        self.assertTrue(all(item["from"] == "hardlink" and item["to"] == "copy"
                            for item in created["fallbacks"]))
        self.assertEqual(created["actions"]["Big.dll"], "copy")
        self.assertFalse(os.path.samefile(self.dependency, self.target / "Big.dll"))

    def test_known_cross_volume_is_planned_as_copy(self):
        manifest = self.manifest(link_mode="hardlink")
        with mock.patch.object(ws, "_same_volume", return_value=False):
            plan = ws.plan_workspace(manifest, self.target)
        self.assertTrue(plan["ok"])
        self.assertTrue(all(item["action"] == "copy" for item in plan["files"]))
        self.assertEqual(plan["totals"]["hardlink_count"], 0)

    def test_manifest_hint_and_explicit_override(self):
        hint = self.manifest(link_mode="hardlink")
        override = ws.plan_workspace(hint, self.target, link_mode="copy")
        self.assertEqual(override["link_mode"], "copy")
        self.assertTrue(all(item["action"] == "copy" for item in override["files"]))

        unbiased = self.manifest()
        self.assertNotIn("link_mode", unbiased)
        explicit = ws.plan_workspace(unbiased, self.target, link_mode="hardlink")
        self.assertEqual(explicit["link_mode"], "hardlink")
        if self.supports_links:
            self.assertEqual(self.actions(explicit)["MVPlatform.cfg"], "hardlink")


class VerificationAndIdempotencyTests(LinkModeFixture):
    def test_idempotent_recreate_retains_identical_files(self):
        manifest = self.manifest(link_mode="hardlink")
        first = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(first["ok"], first)

        second = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["copied"], [])
        self.assertEqual(second["hardlinked"], [])
        self.assertEqual(second["fallbacks"], [])
        self.assertEqual(len(second["already_present"]), len(manifest["files"]))
        self.assertTrue(all(action == "already_present" for action in second["actions"].values()))

    def test_verify_detects_tampered_copy_and_recreate_refuses_overwrite(self):
        manifest = self.manifest(link_mode="hardlink")
        first = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(first["ok"], first)

        tampered = self.target / "Project/中文.xml"
        tampered.write_bytes(b"tampered")
        verification = ws.verify_workspace(self.target, manifest=manifest)
        self.assertFalse(verification["ok"])
        self.assertEqual(verification["errors"][0]["code"], "hash_mismatch")

        refused = ws.create_workspace(manifest, self.target, apply=True)
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["errors"][0]["code"], "preflight_failed")
        self.assertEqual(tampered.read_bytes(), b"tampered")

    def test_source_change_is_detected_before_reusing_existing_target(self):
        manifest = self.manifest(link_mode="copy")
        self.machine_config.write_bytes(b"changed-after-manifest")
        plan = ws.plan_workspace(manifest, self.target)
        self.assertFalse(plan["ok"])
        self.assertTrue(any(error["code"] == "preflight_failed" for error in plan["errors"]))


class DefaultCopyModeTests(LinkModeFixture):
    def test_default_copy_mode_is_unchanged(self):
        manifest = self.manifest()
        self.assertNotIn("link_mode", manifest)
        plan = ws.plan_workspace(manifest, self.target)
        self.assertEqual(plan["link_mode"], "copy")
        self.assertTrue(all(item["action"] == "copy" for item in plan["files"]))
        self.assertEqual(plan["totals"]["hardlink_count"], 0)
        self.assertEqual(plan["totals"]["hardlink_size"], 0)

        created = ws.create_workspace(manifest, self.target, apply=True)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["hardlinked"], [])
        self.assertEqual(created["fallbacks"], [])
        self.assertEqual(len(created["copied"]), len(manifest["files"]))
        self.assertFalse(os.path.samefile(self.dependency, self.target / "Big.dll"))
        self.assertFalse(os.path.samefile(self.project_xml, self.target / "Project/中文.xml"))
        self.assertGreater(created["totals"]["copy_size"], 0)

    def test_explicit_copy_manifest_keeps_copy_semantics(self):
        manifest = self.manifest(link_mode="copy")
        self.assertEqual(manifest["link_mode"], "copy")
        plan = ws.plan_workspace(manifest, self.target)
        self.assertEqual(plan["link_mode"], "copy")
        self.assertTrue(all(item["action"] == "copy" for item in plan["files"]))


class IsolatedTuneLinkModeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.cfg = RuntimeConfig.load(
            bin_dir=root / "source_bin",
            project_dir=root / "source_bin" / "Project",
            state_dir=root / "state",
        )
        self.source_bin = root / "source_bin"
        self.target = root / "state" / "tune_workspaces" / "iso1"
        self.context = {
            "project": "demo", "component": "Tool-1", "algo": "Tool",
            "links": {}, "roi": None, "baseline_params": {},
        }

    def _call(self, **kwargs):
        base = dict(
            project="demo",
            component="Tool-1",
            space={"阈值": ["45"]},
            objective={"metric": "处理时间(us)", "goal": "minimize"},
            max_evals=1,
            confirm_live=True,
        )
        base.update(kwargs)
        return tuning_isolated.algo_isolated_tune(self.cfg, **base)

    def _patches(self, *, create_payload=None, source_running=False):
        summary = {
            "ok": True,
            "source_bin_dir": str(self.source_bin),
            "target_dir": str(self.target),
            "link_mode": "hardlink",
            "file_count": 3,
            "totals": {"copy_count": 1, "hardlink_count": 2, "already_present_count": 0,
                       "copy_size": 10, "hardlink_size": 900},
        }
        created = create_payload or {
            "ok": True, "copied": ["Project/demo.xml"], "hardlinked": ["a.dll", "b.dll"],
            "already_present": [], "fallbacks": [], "state": "ready",
            "totals": {"copy_count": 1, "hardlink_count": 2, "already_present_count": 0,
                       "copy_size": 10, "hardlink_size": 900},
        }
        return [
            mock.patch.object(tuning_isolated, "_workspace_plan",
                              return_value=(self.source_bin, self.target, {"files": []}, summary)),
            mock.patch.object(tuning_isolated, "_source_host_running", return_value=source_running),
            mock.patch.object(tuning_isolated.workspace, "create_workspace", return_value=created),
            mock.patch.object(tuning_isolated.host_dom, "host_start",
                              return_value=CommandResult(data={"started": True})),
            mock.patch.object(tuning_isolated, "_wait_host_ready",
                              return_value={"running": True, "webapi_online": True}),
            mock.patch.object(tuning_isolated, "_stop_isolated_host",
                              return_value={"ok": True, "forced": False}),
            mock.patch.object(tuning_isolated.tuning_live, "algo_live_tune",
                              return_value=CommandResult(data={"algo": "Tool", "results": [],
                                                               "valid_count": 0, "best": None}, text="ok")),
            mock.patch.object(tuning_isolated.tune_run_store, "write_run_record",
                              return_value={"run_id": "run1", "run_dir": str(self.target / "run")}),
            mock.patch.object(tuning_isolated.algo_dom, "_resolve_component_tune_context",
                              return_value=dict(self.context)),
        ]

    def test_plan_only_exposes_link_mode_and_counts(self):
        patches = self._patches()
        with patches[0] as plan_call, patches[1], patches[2] as create, patches[3], \
                patches[4], patches[5], patches[6], patches[7], patches[8]:
            result = self._call(confirm_live=False, link_mode="hardlink")
        self.assertEqual(result.data["link_mode"], "hardlink")
        self.assertEqual(result.data["workspace_link_counts"]["hardlink_count"], 2)
        self.assertEqual(result.data["plan"]["link_mode"], "hardlink")
        self.assertEqual(result.data["plan"]["workspace_plan"]["link_mode"], "hardlink")
        self.assertEqual(plan_call.call_args.kwargs["link_mode"], "hardlink")
        create.assert_not_called()

    def test_apply_passes_link_mode_and_records_actual_counts(self):
        patches = self._patches()
        with patches[0], patches[1], patches[2] as create, patches[3], patches[4], \
                patches[5], patches[6], patches[7] as record, patches[8]:
            result = self._call(link_mode="hardlink")
        self.assertEqual(create.call_args.kwargs["link_mode"], "hardlink")
        self.assertEqual(result.data["link_mode"], "hardlink")
        self.assertEqual(result.data["isolated"]["link_mode"], "hardlink")
        self.assertEqual(result.data["workspace_link_counts"]["hardlink_count"], 2)
        self.assertEqual(result.data["workspace_link_counts"]["copy_count"], 1)
        args = record.call_args.kwargs["args"]
        self.assertEqual(args["link_mode"], "hardlink")
        self.assertEqual(args["workspace_link_counts"]["hardlink_count"], 2)
        self.assertEqual(args["workspace_link_counts"]["copy_count"], 1)

    def test_invalid_link_mode_is_rejected_before_planning(self):
        with self.assertRaises(UsageError):
            self._call(link_mode="symlink")
        self.assertEqual(tuning_isolated._link_mode("copy"), "copy")
        self.assertEqual(tuning_isolated._link_mode(None), "copy")


if __name__ == "__main__":
    unittest.main()
