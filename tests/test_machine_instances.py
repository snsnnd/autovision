"""Machine-level MVP instance registry, CLI selection and Runner environment tests."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from vision_cli import cli, hub_runner as hr, machine_instances as mi
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError


class MachineInstanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.main_bin = self.root / "main"
        self.main_project = self.main_bin / "Project"
        self.main_project.mkdir(parents=True)
        (self.main_project / "Demo.xml").write_text("<Project/>", encoding="utf-8")
        self.main_state = self.root / "state"
        self.main_state.mkdir()
        self.child_bin = self.root / "child"
        self.child_project = self.child_bin / "Project"
        self.child_project.mkdir(parents=True)
        (self.child_project / "Demo.xml").write_text("<Project/>", encoding="utf-8")
        self.child_id = "a" * 32
        self.child_state = self.main_state / "instances" / self.child_id
        self.child_state.mkdir(parents=True)
        (self.main_state / "ipc_client.json").write_text(json.dumps({
            "bin_dir": str(self.main_bin), "project_dir": str(self.main_project),
            "state_dir": str(self.main_state), "locked_project": "Demo",
            "line_name": "主工位", "daemon_port": 18790,
            "instances": [{
                "id": self.child_id, "name": "副工位", "bin_dir": str(self.child_bin),
                "project_dir": str(self.child_project), "state_dir": str(self.child_state),
                "project": "Demo", "daemon_port": 18791,
            }],
        }, ensure_ascii=False), encoding="utf-8")
        self.cfg = RuntimeConfig.load(bin_dir=self.main_bin, project_dir=self.main_project, state_dir=self.main_state)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_registry_lists_primary_and_child_without_merging_state(self) -> None:
        rows = mi.list_instances(self.cfg)
        self.assertEqual([r["id"] for r in rows], ["main", self.child_id])
        self.assertEqual(rows[0]["project"], "Demo")
        self.assertEqual(rows[1]["state_dir"], str(self.child_state.resolve()))
        self.assertEqual(mi.resolve_instance(self.cfg, self.child_id)["cfg"].bin_dir, self.child_bin.resolve())
        self.assertEqual(mi.resolve_instance(self.cfg, "副工位")["id"], self.child_id)
        with self.assertRaisesRegex(UsageError, "不唯一"):
            mi.resolve_instance(self.cfg, "Demo")
        with self.assertRaisesRegex(UsageError, "未找到"):
            mi.resolve_instance(self.cfg, "missing")

    def test_report_is_machine_scoped_with_instance_inventory(self) -> None:
        report = hr.build_runner_report(self.cfg, client_version="AutoVision Edge test")
        env = report["environment"]
        self.assertEqual(env["machine_scope"], "machine")
        self.assertEqual(env["default_instance"], "main")
        self.assertEqual([x["id"] for x in env["instances"]], ["main", self.child_id])
        self.assertEqual(len(env["instances"][1]["projects"]), 1)
        self.assertNotIn("token", json.dumps(env))

    def test_cli_global_instance_selects_instance_and_rejects_conflicting_paths(self) -> None:
        args = argparse.Namespace(bin_dir=None, project_dir=None, state_dir=str(self.main_state),
                                  instance="副工位")
        resolved = cli._cfg_from_args(args)
        self.assertEqual(resolved.bin_dir, self.child_bin.resolve())
        self.assertEqual(resolved.state_dir, self.child_state.resolve())
        conflict = argparse.Namespace(bin_dir=str(self.main_bin), project_dir=None,
                                      state_dir=str(self.main_state), instance="副工位")
        with self.assertRaisesRegex(UsageError, "不能与"):
            cli._cfg_from_args(conflict)

    def test_runner_step_receives_selected_instance_env_and_placeholders(self) -> None:
        record = mi.resolve_instance(self.cfg, self.child_id)
        rc, out, err, _ = hr._run_step(
            record["cfg"], self.root, sys.executable,
            ["-c", "import os;print(os.environ['VISION_INSTANCE_ID'],os.environ['VISION_BIN_DIR'],os.environ['VISION_STATE_DIR'])"],
            timeout_seconds=5, cancel_event=threading.Event(), instance=record,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(),
                         f"{self.child_id} {self.child_bin.resolve()} {self.child_state.resolve()}")
        rc, out, err, _ = hr._run_step(
            record["cfg"], self.root, sys.executable,
            ["-c", "import sys;print(sys.argv[1])", "${INSTANCE_ID}"],
            timeout_seconds=5, cancel_event=threading.Event(), instance=record,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), self.child_id)

    def test_job_selector_priority_and_default(self) -> None:
        self.assertEqual(hr._job_instance_selector({}, {}, "main"), "main")
        self.assertEqual(hr._job_instance_selector({"instance_id": "b"}, {"instance": "a"}), "b")
        self.assertEqual(hr._job_instance_selector({}, {"instance": "a"}), "a")
        self.assertEqual(hr._job_instance_selector({}, {"instance": "auto"}, "副工位"), "副工位")
        self.assertEqual(hr._job_instance_selector({}, {}, "副工位"), "副工位")

    def test_job_auto_routes_unique_project_and_explicit_selector_wins(self) -> None:
        data = json.loads((self.main_state / "ipc_client.json").read_text(encoding="utf-8"))
        data["instances"][0]["project"] = "Second"
        (self.main_state / "ipc_client.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        deploy = {"steps": [{"executable": "vcli", "args": [
            "hub", "field-deploy", "--bundle-dir", "project", "--as", "Second", "--apply", "--json"]}]}
        self.assertEqual(hr._resolve_job_instance(self.cfg, {}, deploy)["id"], self.child_id)
        validate = {"steps": [{"executable": "vcli", "args": [
            "project", "validate", "project/Second.xml", "--strict", "--json"]}]}
        self.assertEqual(hr._pipeline_project_name(validate), "Second")
        self.assertEqual(hr._resolve_job_instance(self.cfg, {}, validate)["id"], self.child_id)
        self.assertEqual(hr._resolve_job_instance(self.cfg, {}, {"steps": []})["id"], "main")
        self.assertEqual(hr._resolve_job_instance(self.cfg, {"instance_id": "main"}, deploy)["id"], "main")
        diagnose = {"steps": [{"executable": "vcli", "args": [
            "hub", "field-diagnose", "Second", "--out-dir", "diag_report", "--json"]}]}
        self.assertEqual(hr._resolve_job_instance(self.cfg, {}, diagnose)["id"], self.child_id)


if __name__ == "__main__":
    unittest.main()
