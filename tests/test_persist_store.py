"""Phase 9 persist-plan storage tests: durability, locking, conflicts, partial apply."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from vision_cli import persist_store, xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import runtime as rt_dom
from vision_cli.errors import ValidationError


def _make_cfg(tmp: Path) -> RuntimeConfig:
    (tmp / "bin").mkdir(parents=True, exist_ok=True)
    (tmp / "projects").mkdir(parents=True, exist_ok=True)
    (tmp / "state").mkdir(parents=True, exist_ok=True)
    return RuntimeConfig.load(
        bin_dir=tmp / "bin",
        project_dir=tmp / "projects",
        state_dir=tmp / "state",
    )


class PersistPlanStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = _make_cfg(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_plan_is_upgraded_and_merged(self) -> None:
        path = rt_dom.persist_plan_path(self.cfg, "legacy")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"project": "legacy", "pairs": {"组件管理器.用户注释": "old"}}),
                        encoding="utf-8")

        returned = rt_dom.queue_persist_writes(
            self.cfg, "legacy", [{"attribute": "组件管理器.产品型号", "readback": "A1"}]
        )
        self.assertEqual(returned, path)
        plan = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(plan["schema_version"], persist_store.SCHEMA_VERSION)
        self.assertEqual(plan["version"], 2)
        self.assertEqual(plan["pairs"], {"组件管理器.用户注释": "old", "组件管理器.产品型号": "A1"})
        self.assertIsNotNone(plan["previous_pairs_hash"])
        self.assertEqual(plan["updated_at"], plan["updated_at"].strip())
        self.assertFalse((path.parent / (path.name + ".tmp")).exists())

    def test_second_queue_increments_version_and_hash(self) -> None:
        rt_dom.queue_persist_writes(self.cfg, "v", [{"attribute": "组件管理器.用户注释", "readback": "1"}])
        first = json.loads(rt_dom.persist_plan_path(self.cfg, "v").read_text(encoding="utf-8"))
        rt_dom.queue_persist_writes(self.cfg, "v", [{"attribute": "组件管理器.产品型号", "readback": "2"}])
        second = json.loads(rt_dom.persist_plan_path(self.cfg, "v").read_text(encoding="utf-8"))
        self.assertEqual(second["version"], first["version"] + 1)
        self.assertNotEqual(second["previous_pairs_hash"], first["previous_pairs_hash"])

    def test_corrupt_plan_is_not_overwritten(self) -> None:
        path = rt_dom.persist_plan_path(self.cfg, "broken")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(ValidationError):
            rt_dom.queue_persist_writes(
                self.cfg, "broken", [{"attribute": "组件管理器.用户注释", "readback": "new"}]
            )
        self.assertEqual(path.read_bytes(), before)

        applied = rt_dom.apply_pending_persist(self.cfg, "broken")
        self.assertIsNotNone(applied)
        assert applied is not None
        self.assertTrue(applied["corrupt"])
        self.assertFalse(applied["applied"])
        self.assertEqual(path.read_bytes(), before)

    def test_concurrent_same_key_conflict_stays_pending(self) -> None:
        rt_dom.queue_persist_writes(self.cfg, "c", [{"attribute": "组件管理器.用户注释", "readback": "first"}])
        rt_dom.queue_persist_writes(self.cfg, "c", [{"attribute": "组件管理器.用户注释", "readback": "second"}])
        plan = persist_store.load_plan(self.cfg, "c")
        assert plan is not None
        self.assertEqual(plan["pairs"]["组件管理器.用户注释"], "first")
        self.assertEqual(plan["conflicts"]["组件管理器.用户注释"]["incoming"], "second")

        # Idempotent re-queue of the existing value must not erase the conflict.
        rt_dom.queue_persist_writes(self.cfg, "c", [{"attribute": "组件管理器.用户注释", "readback": "first"}])
        plan = persist_store.load_plan(self.cfg, "c")
        assert plan is not None
        self.assertIn("组件管理器.用户注释", plan["conflicts"])

        resolved = persist_store.resolve_conflict(
            self.cfg, "c", "组件管理器.用户注释", take="incoming"
        )
        self.assertEqual(resolved["value"], "second")
        plan = persist_store.load_plan(self.cfg, "c")
        assert plan is not None
        self.assertEqual(plan["conflicts"], {})

    def test_disjoint_concurrent_queues_do_not_lose_updates(self) -> None:
        attrs = [f"组件管理器.属性{i}" for i in range(12)]
        barrier = threading.Barrier(len(attrs))

        def worker(attr: str) -> None:
            barrier.wait()
            rt_dom.queue_persist_writes(self.cfg, "parallel", [{"attribute": attr, "readback": attr[-1]}])

        threads = [threading.Thread(target=worker, args=(a,)) for a in attrs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
        plan = persist_store.load_plan(self.cfg, "parallel")
        assert plan is not None
        self.assertEqual(set(plan["pairs"]), set(attrs))

    def test_missing_project_xml_keeps_plan_pending(self) -> None:
        rt_dom.queue_persist_writes(self.cfg, "ghost", [{"attribute": "组件管理器.用户注释", "readback": "x"}])
        path = rt_dom.persist_plan_path(self.cfg, "ghost")
        applied = rt_dom.apply_pending_persist(self.cfg, "ghost")
        self.assertIsNotNone(applied)
        assert applied is not None
        self.assertFalse(applied["applied"])
        self.assertEqual(applied["skipped"], {"组件管理器.用户注释": "project_xml_missing"})
        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["pairs"],
                         {"组件管理器.用户注释": "x"})

    def test_partial_apply_keeps_only_uncommitted_pairs(self) -> None:
        proj = self.cfg.project_dir / "part.xml"
        xs.ProjectDocument.blank(proj).commit(apply=True, backup_root=self.root / "bak", strict=True)
        rt_dom.queue_persist_writes(self.cfg, "part", [
            {"attribute": "组件管理器.用户注释", "readback": "kept"},
            {"attribute": "不存在组件.属性", "readback": "skip"},
            {"attribute": "badkey", "readback": "skip"},
        ])
        with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
            applied = rt_dom.apply_pending_persist(self.cfg, "part")
        assert applied is not None
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["pairs"], {"组件管理器.用户注释": "kept"})
        self.assertIn("不存在组件.属性", applied["skipped"])
        self.assertIn("badkey", applied["skipped"])
        self.assertEqual(applied["plan_state"], "kept_pending")
        plan = persist_store.load_plan(self.cfg, "part")
        assert plan is not None
        self.assertEqual(plan["pairs"], {"不存在组件.属性": "skip", "badkey": "skip"})
        self.assertEqual(plan["last_apply"]["applied"], ["组件管理器.用户注释"])

    def test_full_apply_deletes_plan(self) -> None:
        proj = self.cfg.project_dir / "full.xml"
        xs.ProjectDocument.blank(proj).commit(apply=True, backup_root=self.root / "bak", strict=True)
        rt_dom.queue_persist_writes(self.cfg, "full", [
            {"attribute": "组件管理器.用户注释", "readback": "done"},
        ])
        path = rt_dom.persist_plan_path(self.cfg, "full")
        with mock.patch("vision_cli.xml_store.assert_no_holders", return_value=None):
            applied = rt_dom.apply_pending_persist(self.cfg, "full")
        assert applied is not None
        self.assertTrue(applied["applied"])
        self.assertFalse(path.exists())

    def test_plan_snapshot_reports_pending_and_conflicts(self) -> None:
        rt_dom.queue_persist_writes(self.cfg, "snap", [{"attribute": "组件管理器.用户注释", "readback": "a"}])
        rt_dom.queue_persist_writes(self.cfg, "snap", [{"attribute": "组件管理器.用户注释", "readback": "b"}])
        snap = persist_store.plan_snapshot(self.cfg, "snap")
        self.assertTrue(snap["exists"])
        self.assertEqual(snap["pairs"], 1)
        self.assertEqual(snap["conflicts"], 1)
        self.assertEqual(snap["conflict_keys"], ["组件管理器.用户注释"])


if __name__ == "__main__":
    unittest.main()
