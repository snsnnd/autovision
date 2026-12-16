"""Tests for `state status|gc`, `attr checkpoint-list|checkpoint-del`, and C-script ABI warning."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import history_store as hs, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.errors import UsageError
from vision_cli.domains import flow as flow_dom
from vision_cli.domains import memo as memo_dom
from vision_cli.domains import onboard as onboard_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import runtime as rt_dom
from vision_cli.domains import script as script_dom
from vision_cli.domains import state as state_dom


def _make_cfg(tmp: Path) -> RuntimeConfig:
    proj_dir = tmp / "projects"
    state_dir = tmp / "state"
    proj_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(project_dir=proj_dir, state_dir=state_dir)


class StateAndCheckpointsTests(unittest.TestCase):
    def test_checkpoint_list_del_and_state_gc_preserves_memos_and_flows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)

            # Seed checkpoints with distinct mtimes
            cp_dir = cfg.state_dir / "checkpoints"
            cp_dir.mkdir(parents=True, exist_ok=True)
            for idx, proj in enumerate(["ProjA", "ProjA", "ProjB"]):
                cid = f"{proj}_20261206_00000{idx}_ckpt"
                p = cp_dir / f"{cid}.json"
                p.write_text(
                    json.dumps({
                        "checkpoint_id": cid,
                        "project": proj,
                        "created_at": f"2026-12-06T00:00:0{idx}",
                        "count": 2,
                        "attrs": {"A.x": str(idx), "A.y": "1"},
                    }),
                    encoding="utf-8",
                )
                os.utime(p, (1_700_000_000 + idx, 1_700_000_000 + idx))

            # Seed backups, shares, replays, history, memos, flows
            for i in range(3):
                b = cfg.backup_dir / f"bak_{i}"
                b.mkdir(parents=True, exist_ok=True)
                f = b / "x.xml"
                f.write_text("x" * 100, encoding="utf-8")
                os.utime(b, (1_700_000_000 + i, 1_700_000_000 + i))
                s = cfg.state_dir / "shares" / f"share_{i}"
                s.mkdir(parents=True, exist_ok=True)
                (s / "BRIEF.md").write_text("brief" * 20, encoding="utf-8")
                os.utime(s, (1_700_000_000 + i, 1_700_000_000 + i))

            rep = cfg.state_dir / "replays" / "old_rep"
            rep.mkdir(parents=True, exist_ok=True)
            (rep / "rep.xml").write_text("<x/>", encoding="utf-8")

            for i in range(5):
                hs.record_event(cfg, op="doctor", dispatch="local", returncode=0, duration_ms=1.0, output_bytes=50)

            memo_dom.memo_set(cfg, project="ProjA", tag="warning", text="do not delete me", pinned=True)
            flow_dom.flow_save(
                cfg,
                "keep_macro",
                spec_json=json.dumps({"steps": [{"args": ["doctor"]}]}),
                apply=True,
            )

            # 1. attr checkpoint-list filters cleanly
            all_cp = rt_dom.attr_checkpoint_list(cfg)
            self.assertEqual(all_cp.data["count"], 3)
            proja_cp = rt_dom.attr_checkpoint_list(cfg, project="ProjA")
            self.assertEqual(proja_cp.data["count"], 2)
            self.assertEqual(proja_cp.data["checkpoints"][0]["checkpoint_id"], "ProjA_20261206_000001_ckpt")

            # 2. attr checkpoint-del --keep-last preview & apply
            prev_del = rt_dom.attr_checkpoint_del(cfg, keep_last=1, project="ProjA", apply=False)
            self.assertFalse(prev_del.data["applied"])
            self.assertEqual(prev_del.data["count"], 1)
            self.assertEqual(rt_dom.attr_checkpoint_list(cfg, project="ProjA").data["count"], 2)

            done_del = rt_dom.attr_checkpoint_del(cfg, keep_last=1, project="ProjA", apply=True)
            self.assertTrue(done_del.data["applied"])
            self.assertEqual(rt_dom.attr_checkpoint_list(cfg, project="ProjA").data["count"], 1)
            # ProjB checkpoint untouched
            self.assertEqual(rt_dom.attr_checkpoint_list(cfg, project="ProjB").data["count"], 1)

            # 3. state status reports buckets & totals
            st = state_dom.state_status(cfg)
            bucket_names = {b["bucket"] for b in st.data["buckets"]}
            self.assertIn("backups", bucket_names)
            self.assertIn("memos", bucket_names)
            self.assertIn("flows", bucket_names)
            self.assertGreater(st.data["total_bytes"], 0)

            # 4. state gc preview vs --apply preserves memos and flows
            gc_prev = state_dom.state_gc(
                cfg, keep_backups=1, keep_checkpoints=1, keep_shares=1, keep_history=2, purge_replays=True, apply=False
            )
            self.assertFalse(gc_prev.data["applied"])
            self.assertEqual(gc_prev.data["scope_states"], {"local": "unchanged"})
            self.assertGreater(gc_prev.data["items_count"], 0)
            self.assertTrue(rep.exists())

            gc_done = state_dom.state_gc(
                cfg, keep_backups=1, keep_checkpoints=1, keep_shares=1, keep_history=2, purge_replays=True, apply=True
            )
            self.assertTrue(gc_done.data["applied"])
            self.assertEqual(gc_done.data["scope_states"], {"local": "verified"})
            self.assertEqual(len(list(cfg.backup_dir.iterdir())), 1)
            self.assertEqual(len(list((cfg.state_dir / "shares").iterdir())), 1)
            self.assertEqual(len(list((cfg.state_dir / "replays").iterdir())), 0)
            self.assertEqual(hs.compute_stats(cfg)["total_events"], 2)
            # Preview must report the same reclaimable bytes as the real run,
            # including the history bucket that is only truncated on --apply.
            self.assertAlmostEqual(
                gc_prev.data["reclaimed_bytes"], gc_done.data["reclaimed_bytes"], delta=2
            )
            # Memos & saved flows remain intact!
            self.assertEqual(memo_dom.memo_list(cfg, project="ProjA").data["count"], 1)
            self.assertEqual(flow_dom.flow_list(cfg).data["count"], 1)

    def test_state_status_and_gc_manage_tune_runs_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            tr_dir = cfg.state_dir / "tune_runs"
            ev_dir = cfg.state_dir / "evidence"
            tr_dir.mkdir(parents=True, exist_ok=True)
            ev_dir.mkdir(parents=True, exist_ok=True)
            base = 1_700_000_000
            for i in range(1, 5):
                r = tr_dir / f"r{i}"
                r.mkdir()
                (r / "run.json").write_text("x" * (i * 100), encoding="utf-8")
                os.utime(r, (base + i, base + i))
                e = ev_dir / f"e{i}"
                e.mkdir()
                (e / "result.json").write_text("y" * (i * 10), encoding="utf-8")
                os.utime(e, (base + i, base + i))

            # Protected state that must survive GC
            memo_dom.memo_set(cfg, project="ProjA", tag="warning", text="keep me", pinned=True)
            flow_dom.flow_save(
                cfg,
                "keep_macro",
                spec_json=json.dumps({"steps": [{"args": ["doctor"]}]}),
                apply=True,
            )

            # 1. status reports both buckets with file counts/bytes
            st = state_dom.state_status(cfg)
            buckets = {b["bucket"]: b for b in st.data["buckets"]}
            self.assertIn("tune_runs", buckets)
            self.assertIn("evidence", buckets)
            self.assertEqual(buckets["tune_runs"]["files"], 4)
            self.assertEqual(buckets["tune_runs"]["bytes"], 100 + 200 + 300 + 400)
            self.assertEqual(buckets["evidence"]["files"], 4)
            self.assertEqual(buckets["evidence"]["bytes"], 10 + 20 + 30 + 40)

            # 2. preview prunes nothing
            prev = state_dom.state_gc(cfg, keep_tune_runs=2, keep_evidence=1, apply=False)
            self.assertFalse(prev.data["applied"])
            tune_actions = [a for a in prev.data["actions"] if a["bucket"] == "tune_runs"]
            ev_actions = [a for a in prev.data["actions"] if a["bucket"] == "evidence"]
            self.assertEqual({Path(a["path"]).name for a in tune_actions}, {"r1", "r2"})
            self.assertEqual({Path(a["path"]).name for a in ev_actions}, {"e1", "e2", "e3"})
            self.assertTrue(all(a["removed"] is False for a in tune_actions + ev_actions))
            self.assertEqual(len(list(tr_dir.iterdir())), 4)
            self.assertEqual(len(list(ev_dir.iterdir())), 4)

            # 3. apply keeps the newest N and deletes older entries only
            done = state_dom.state_gc(cfg, keep_tune_runs=2, keep_evidence=1, apply=True)
            self.assertTrue(done.data["applied"])
            self.assertEqual({p.name for p in tr_dir.iterdir()}, {"r3", "r4"})
            self.assertEqual({p.name for p in ev_dir.iterdir()}, {"e4"})
            self.assertEqual(done.data["reclaimed_bytes"], (100 + 200) + (10 + 20 + 30))
            self.assertEqual(done.data["effect_tier"], "applied_to_disk")
            self.assertTrue(done.data["persisted_to_disk"])

            # memos/flows remain intact
            self.assertEqual(memo_dom.memo_list(cfg, project="ProjA").data["count"], 1)
            self.assertEqual(flow_dom.flow_list(cfg).data["count"], 1)

            # 4. re-running GC is idempotent
            again = state_dom.state_gc(cfg, keep_tune_runs=2, keep_evidence=1, apply=True)
            self.assertEqual(again.data["items_count"], 0)
            self.assertEqual(again.data["reclaimed_bytes"], 0)
            self.assertEqual({p.name for p in tr_dir.iterdir()}, {"r3", "r4"})
            self.assertEqual({p.name for p in ev_dir.iterdir()}, {"e4"})

            # 5. negative keep values are rejected
            with self.assertRaises(UsageError):
                state_dom.state_gc(cfg, keep_tune_runs=-1, apply=False)
            with self.assertRaises(UsageError):
                state_dom.state_gc(cfg, keep_evidence=-1, apply=False)

    def test_state_status_and_gc_manage_tune_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))

            tw_dir = cfg.state_dir / "tune_workspaces"
            tw_dir.mkdir(parents=True, exist_ok=True)
            base = 1_700_000_000
            for i in range(1, 6):
                w = tw_dir / f"w{i}"
                w.mkdir()
                (w / "workspace.json").write_text("x" * (i * 100), encoding="utf-8")
                os.utime(w, (base + i, base + i))

            # Protected state that must survive GC
            memo_dom.memo_set(cfg, project="ProjA", tag="warning", text="keep me", pinned=True)
            flow_dom.flow_save(
                cfg,
                "keep_macro",
                spec_json=json.dumps({"steps": [{"args": ["doctor"]}]}),
                apply=True,
            )

            # 1. status reports tune_workspaces as its own bucket
            st = state_dom.state_status(cfg)
            buckets = {b["bucket"]: b for b in st.data["buckets"]}
            self.assertIn("tune_workspaces", buckets)
            self.assertEqual(buckets["tune_workspaces"]["files"], 5)
            self.assertEqual(buckets["tune_workspaces"]["bytes"], sum(i * 100 for i in range(1, 6)))
            self.assertIsNotNone(buckets["tune_workspaces"]["latest_mtime"])
            self.assertNotIn("tune_workspaces", buckets.get("other", {}).get("entries", []))

            # 2. preview keeps all entries on disk
            prev = state_dom.state_gc(cfg, keep_tune_workspaces=3, apply=False)
            self.assertFalse(prev.data["applied"])
            self.assertEqual(prev.data["effect_tier"], "previewed")
            self.assertFalse(prev.data["persisted_to_disk"])
            tw_actions = [a for a in prev.data["actions"] if a["bucket"] == "tune_workspaces"]
            self.assertEqual({Path(a["path"]).name for a in tw_actions}, {"w1", "w2"})
            self.assertTrue(all(a["removed"] is False for a in tw_actions))
            self.assertEqual({p.name for p in tw_dir.iterdir()}, {"w1", "w2", "w3", "w4", "w5"})

            # 3. apply keeps the newest 3 and deletes older entries only
            done = state_dom.state_gc(cfg, keep_tune_workspaces=3, apply=True)
            self.assertTrue(done.data["applied"])
            self.assertEqual({p.name for p in tw_dir.iterdir()}, {"w3", "w4", "w5"})
            self.assertEqual(done.data["reclaimed_bytes"], 100 + 200)
            self.assertEqual(done.data["effect_tier"], "applied_to_disk")
            self.assertTrue(done.data["persisted_to_disk"])

            # memos/flows remain intact
            self.assertEqual(memo_dom.memo_list(cfg, project="ProjA").data["count"], 1)
            self.assertEqual(flow_dom.flow_list(cfg).data["count"], 1)

            # 4. re-running GC is idempotent
            again = state_dom.state_gc(cfg, keep_tune_workspaces=3, apply=True)
            self.assertEqual(again.data["items_count"], 0)
            self.assertEqual(again.data["reclaimed_bytes"], 0)
            self.assertEqual({p.name for p in tw_dir.iterdir()}, {"w3", "w4", "w5"})

            # 5. negative keep values are rejected
            with self.assertRaises(UsageError):
                state_dom.state_gc(cfg, keep_tune_workspaces=-1, apply=False)

    def test_c_script_abi_mismatch_warning_and_updated_onboard_rules(self) -> None:
        from vision_cli.domains import comp as comp_dom

        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            donor_xml = xs.recalc_verify_len(
                '<VerifyFileLen>0000000000000000</VerifyFileLen>\r\n'
                + xs._BLANK_MANAGER
                + '<Component name="C语言脚本组件" type="1"><创建的组件 type="1"><Val>C语言脚本组件-9;</Val></创建的组件></Component>\r\n'
                + '<Component name="C语言脚本组件-9" type="2"><区域位置 type="1"><Val>(10,10),(120,140)</Val></区域位置>'
                + '<组件源代码文件 type="6"><Val></Val></组件源代码文件></Component>\r\n'
            )
            proj_xml = cfg.project_dir / "AbiProj.xml"
            doc = xs.ProjectDocument.blank(proj_xml)
            added_comp = doc.add_component("C语言脚本组件", from_text=donor_xml)
            with mock.patch("vision_cli.xml_store.assert_no_holders"):
                doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)
                script_dom.script_write(
                    cfg,
                    "AbiProj",
                    "wrong_abi.c",
                    content="int OnImageProc(int id) { return 0; }\n",
                    verify=False,
                    apply=True,
                )
                comp_dom.comp_set(cfg, "AbiProj", [f"{added_comp}.组件源代码文件=wrong_abi.c"], apply=True)

            val = proj_dom.project_validate(cfg, "AbiProj", strict=True)
            self.assertTrue(val.data["ok"], val.data["errors"])
            self.assertTrue(any("ABI 疑似错配" in w for w in val.data["warnings"]), val.data["warnings"])

            ob = onboard_dom.onboard(cfg)
            rules_txt = "\n".join(ob.data["hard_rules"])
            self.assertIn("--min-json", rules_txt)
            self.assertNotIn("后续命令加 `--via-daemon`", rules_txt)


if __name__ == "__main__":
    unittest.main()
