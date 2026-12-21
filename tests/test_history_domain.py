"""Tests for CLI usage journal (`events.jsonl`), `history` commands, daemon/flow trace links, and onboard memory."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import cli, history_store as hs
from vision_cli.config import RuntimeConfig
from vision_cli.daemon import VcliDaemonServer
from vision_cli.domains import history as hist_dom
from vision_cli.domains import onboard as onboard_dom


def _make_cfg(tmp: Path) -> RuntimeConfig:
    proj_dir = tmp / "projects"
    state_dir = tmp / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(project_dir=proj_dir, state_dir=state_dir)


class HistoryDomainTests(unittest.TestCase):
    def test_rpc_inherits_server_roots_and_history_filter_preserves_operation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            server = VcliDaemonServer(cfg)
            with mock.patch.dict("os.environ", {
                "VISION_PROJECT_DIR": str(Path(td) / "other"),
                "VISION_STATE_DIR": str(Path(td) / "other-state"),
            }):
                event = server.execute_cli(["project", "info", "missing"])["envelope"]
                self.assertIn(str(cfg.project_dir), event["error"])
                for flags, count in [([], 1), (["--op", "project.info"], 1), (["--op", "attr.get"], 0)]:
                    result = server.execute_cli(["history", "list", *flags])["envelope"]
                    self.assertEqual(result["operation"], "history.list")
                    self.assertEqual(result["data"]["count"], count)
                    self.assertEqual(Path(result["data"]["history_file"]), hs.events_path(cfg))
                other = Path(td) / "explicit"
                event = server.execute_cli(["project", "info", "missing", "--project-dir", str(other)])["envelope"]
                self.assertIn(str(other), event["error"])

    def test_local_daemon_flow_trace_stats_filters_clear_and_onboard_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)

            # 1. Local read-only call + local failing call -> recorded once each
            with mock.patch.dict("os.environ", {"VCLI_NO_AUTO_DAEMON": "1"}):
                buf1 = io.StringIO()
                with contextlib.redirect_stdout(buf1):
                    rc1 = cli.main([
                        "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "project", "list", "--min-json",
                    ])
                self.assertEqual(rc1, 0)

                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = cli.main([
                        "--bin-dir", str(cfg.bin_dir),
                        "--project-dir", str(cfg.project_dir),
                        "--state-dir", str(cfg.state_dir),
                        "project", "info", "MissingHistProj", "--min-json",
                    ])
                self.assertNotEqual(rc2, 0)

            # 2. Auto-daemon flow run (mutating blueprint-apply + validate) links trace_id cleanly
            bp_flow = {
                "vars": {"proj": "HistProj"},
                "steps": [
                    {
                        "id": "bp",
                        "args": ["project", "blueprint-apply", "--spec", "-", "--project", "${vars.proj}", "--apply"],
                        "stdin_json": {
                            "project": "TemplateOnly",
                            "nodes": [{"alias": "cam", "type": "虚拟相机设备"}],
                        },
                        "expose": True,
                    },
                    {"id": "val", "args": ["project", "validate", "${vars.proj}", "--strict"]},
                ],
            }
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                srv = VcliDaemonServer(cfg)
                srv.start()
                try:
                    buf3 = io.StringIO()
                    with mock.patch("sys.stdin", io.StringIO(json.dumps(bp_flow))):
                        with contextlib.redirect_stdout(buf3):
                            rc3 = cli.main([
                                "--bin-dir", str(cfg.bin_dir),
                                "--project-dir", str(cfg.project_dir),
                                "--state-dir", str(cfg.state_dir),
                                "flow", "run", "--spec", "-", "--min-json",
                            ])
                    self.assertEqual(rc3, 0, buf3.getvalue())
                    flow_env = json.loads(buf3.getvalue().strip())
                    trace_id = flow_env["data"]["trace_id"]
                finally:
                    srv.shutdown()

            # 3. Verify events: 2 local + 2 flow_step + 1 daemon_rpc (flow.run) = 5 events; history.* does not pollute
            all_ev = hist_dom.history_list(cfg, limit=50)
            self.assertEqual(all_ev.data["count"], 5)
            self.assertEqual(hist_dom.history_list(cfg, limit=50).data["count"], 5)

            mut_only = hist_dom.history_list(cfg, mutating_only=True, project="HistProj")
            self.assertGreaterEqual(mut_only.data["count"], 2)
            self.assertTrue(all(e["mutating"] for e in mut_only.data["events"]))

            err_only = hist_dom.history_list(cfg, errors_only=True)
            self.assertEqual(err_only.data["count"], 1)
            self.assertEqual(err_only.data["events"][0]["project"], "MissingHistProj")

            # 4. Trace lookup returns flow.run + both inner steps sharing trace_id
            tr = hist_dom.history_show(cfg, trace_id)
            self.assertEqual(tr.data["kind"], "trace")
            self.assertEqual(tr.data["count"], 3)
            self.assertEqual(
                [e["op"] for e in tr.data["events"]],
                ["project.blueprint_apply", "project.validate", "flow.run"],
            )
            single = hist_dom.history_show(cfg, err_only.data["events"][0]["event_id"])
            self.assertEqual(single.data["kind"], "event")

            # 5. Stats accurately summarizes counts, errors, mutating, output bytes
            stats = hist_dom.history_stats(cfg)
            self.assertEqual(stats.data["total_events"], 5)
            self.assertEqual(stats.data["ok_count"], 4)
            self.assertEqual(stats.data["error_count"], 1)
            self.assertGreater(stats.data["total_output_bytes"], 0)
            self.assertIn("HistProj", stats.data["recent_projects"])
            # Default stats stay compact; the full per-operation list is opt-in.
            self.assertNotIn("operations", stats.data)
            full_stats = hist_dom.history_stats(cfg, include_operations=True)
            self.assertIn("operations", full_stats.data)

            # 6. onboard --lite surfaces cross-session last_mutation + last_error cleanly
            lite = onboard_dom.onboard(cfg, lite=True)
            self.assertEqual(lite.data["history_events"], 5)
            self.assertEqual(lite.data["last_error"]["project"], "MissingHistProj")
            self.assertEqual(lite.data["last_mutation"]["project"], "HistProj")

            # 7. history clear preview vs --apply (--keep-last)
            prev = hist_dom.history_clear(cfg, keep_last=2, apply=False)
            self.assertFalse(prev.data["applied"])
            self.assertEqual(prev.data["before_count"], 5)
            self.assertEqual(prev.data["after_count"], 2)
            self.assertEqual(hist_dom.history_list(cfg, limit=50).data["count"], 5)

            applied = hist_dom.history_clear(cfg, keep_last=2, apply=True)
            self.assertTrue(applied.data["applied"])
            self.assertEqual(hist_dom.history_list(cfg, limit=50).data["count"], 2)


if __name__ == "__main__":
    unittest.main()
