"""Durable job store: atomic JSON, append-only events, seq, crash tolerance."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from vision_cli.errors import ConflictError, UsageError
from vision_cli.job_store import (
    JOB_JSON,
    JobStore,
    validate_job_id,
)


def _job(job_id: str = "job1", **overrides):
    data = {
        "job_id": job_id,
        "request_id": "req1",
        "argv": ["buffer", "projects"],
        "status": "queued",
        "priority": 0,
        "resources": [],
        "created_at": "2026-12-09T00:00:00.000+00:00",
        "started_at": None,
        "finished_at": None,
        "pid": None,
        "lease": None,
        "max_retries": 0,
        "attempt": 0,
        "attempts": [],
        "result": None,
    }
    data.update(overrides)
    return data


class JobStoreRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = JobStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_get_update_and_layout(self) -> None:
        created = self.store.create(_job())
        self.assertEqual(created["job_id"], "job1")
        job_dir = self.root / "jobs" / "job1"
        self.assertTrue((job_dir / JOB_JSON).is_file())

        updated = self.store.update("job1", status="running", pid=123)
        self.assertEqual(updated["status"], "running")
        self.assertEqual(updated["pid"], 123)
        loaded = self.store.get("job1")
        self.assertEqual(loaded["status"], "running")
        # Atomic replacement leaves no temp files behind.
        self.assertEqual(list(job_dir.glob("*.tmp")), [])

        with self.assertRaises(ConflictError):
            self.store.create(_job())

    def test_result_and_progress_files(self) -> None:
        self.store.create(_job())
        self.store.write_result("job1", {"ok": True, "returncode": 0})
        self.assertEqual(self.store.read_result("job1"), {"ok": True, "returncode": 0})
        self.store.append_progress("job1", "stage one")
        self.store.append_progress("job1", "stage two")
        text = (self.root / "jobs" / "job1" / "progress.jsonl").read_text(encoding="utf-8")
        self.assertEqual(text, "stage one\nstage two\n")

    def test_list_jobs_skips_unreadable_records(self) -> None:
        self.store.create(_job("good"))
        broken = self.root / "jobs" / "broken"
        broken.mkdir(parents=True)
        (broken / JOB_JSON).write_text("{not-json", encoding="utf-8")
        ids = {job["job_id"] for job in self.store.list_jobs()}
        self.assertEqual(ids, {"good"})


class JobStoreEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = JobStore(self.root)
        self.store.create(_job())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_events_are_monotonic_and_after_seq_filters(self) -> None:
        first = self.store.append_event("job1", "queued", {"a": 1})
        second = self.store.append_event("job1", "start", {"b": 2})
        third = self.store.append_event("job1", "done", {"c": 3})
        self.assertEqual([first["seq"], second["seq"], third["seq"]], [1, 2, 3])
        self.assertEqual(self.store.last_seq("job1"), 3)

        events = self.store.read_events("job1")
        self.assertEqual([e["event"] for e in events], ["queued", "start", "done"])
        after = self.store.read_events("job1", after_seq=1)
        self.assertEqual([e["seq"] for e in after], [2, 3])
        self.assertEqual(self.store.read_events("job1", after_seq=3), [])

    def test_new_store_instance_resumes_seq_from_disk(self) -> None:
        self.store.append_event("job1", "queued", {})
        # Simulate a daemon restart: a fresh store over the same directory.
        reopened = JobStore(self.root)
        self.assertEqual(reopened.last_seq("job1"), 1)
        item = reopened.append_event("job1", "start", {})
        self.assertEqual(item["seq"], 2)

    def test_partial_trailing_line_is_ignored_not_corrupting(self) -> None:
        self.store.append_event("job1", "queued", {"ok": True})
        path = self.root / "jobs" / "job1" / "events.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"job_id": "job1", "seq": 2, "event": "sta')  # crash mid-line
        events = self.store.read_events("job1")
        self.assertEqual([e["event"] for e in events], ["queued"])
        # Appending after the partial line still produces a parseable event.
        self.store._next_seq.pop("job1", None)  # force a rescan like a restart
        item = self.store.append_event("job1", "start", {})
        self.assertEqual(item["seq"], 2)
        events = self.store.read_events("job1")
        self.assertEqual([e["event"] for e in events], ["queued", "start"])

    def test_ensure_done_event_is_idempotent(self) -> None:
        self.store.append_event("job1", "start", {})
        first = self.store.ensure_done_event("job1", {"ok": True})
        second = self.store.ensure_done_event("job1", {"ok": False})
        self.assertEqual(first["seq"], second["seq"])
        self.assertEqual(self.store.read_events("job1")[-1]["event"], "done")


class JobStoreValidationTests(unittest.TestCase):
    def test_validate_job_id(self) -> None:
        self.assertEqual(validate_job_id("abc-123_X"), "abc-123_X")
        for bad in ("", "  ", "../x", "a/b", "a\\b", "a.b", "x" * 65, "\x00"):
            with self.assertRaises(UsageError):
                validate_job_id(bad)

    def test_event_and_read_reject_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            with self.assertRaises(UsageError):
                store.append_event("../escape", "x", {})
            with self.assertRaises(UsageError):
                store.read_events("../escape")


class JobStoreRetentionTests(unittest.TestCase):
    def test_sweep_only_removes_terminal_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = JobStore(root)
            store.create(_job("q", status="queued"))
            store.create(_job("r", status="running"))
            for index in range(3):
                jid = f"done{index}"
                store.create(_job(jid, status="succeeded"))
            # Age the terminal job directories so TTL applies, and rely on
            # retain=1 to drop the rest.
            old = time.time() - 10_000
            for jid in ("done0", "done1", "done2"):
                os.utime(root / "jobs" / jid, (old, old))
            # Count-based retention keeps the newest terminal job.
            removed = store.sweep(retain=1)
            self.assertEqual(removed, 2)
            remaining = {job["job_id"] for job in store.list_jobs()}
            self.assertIn("q", remaining)
            self.assertIn("r", remaining)
            self.assertEqual(len([jid for jid in remaining if jid.startswith("done")]), 1)
            # TTL-based retention then removes the aged terminal survivor.
            removed = store.sweep(retain=100, ttl_s=1.0, now=time.time())
            self.assertEqual(removed, 1)
            remaining = {job["job_id"] for job in store.list_jobs()}
            self.assertEqual(remaining, {"q", "r"})


if __name__ == "__main__":
    unittest.main()
