"""Job manager: priority queue, leases, retries, recovery and control."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from vision_cli.errors import ConflictError
from vision_cli.job_manager import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    QUEUED,
    RUNNING,
    SUCCEEDED,
    JobControl,
    JobManager,
    LeaseManager,
)
from vision_cli.job_store import JobStore


def _job_record(job_id: str, status: str = QUEUED, **overrides):
    data = {
        "job_id": job_id,
        "request_id": f"req-{job_id}",
        "argv": ["buffer", "projects"],
        "status": status,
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
        "idempotent": False,
        "error_code": None,
        "error": None,
        "result": None,
    }
    data.update(overrides)
    return data


def _ok_executor(job, control):
    return {"ok": True, "returncode": 0, "operation": "demo", "phase": "ok"}


class _ManagerBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = JobStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _manager(self, executor=_ok_executor, **kwargs) -> JobManager:
        return JobManager(self.store, executor, **kwargs)


class StartPhaseFailureTests(_ManagerBase):
    def test_start_phase_failure_does_not_wedge_the_queue(self) -> None:
        manager = self._manager()
        first = manager.submit(["first"], resources=["cam"])
        second = manager.submit(["second"], resources=["cam"])

        real_update = manager._update_job
        failed_once = {"done": False}

        def flaky_update(job_id, **fields):
            if job_id == first["job_id"] and fields.get("status") == RUNNING and not failed_once["done"]:
                failed_once["done"] = True
                raise RuntimeError("job.json 写入失败")
            return real_update(job_id, **fields)

        with mock.patch.object(manager, "_update_job", side_effect=flaky_update):
            with self.assertRaises(RuntimeError):
                manager.process_next()

        # The running slot, the resource lease and the control handle must all
        # be released, otherwise ``_claim_next`` would never claim again.
        self.assertIsNone(manager._running_id)
        self.assertEqual(dict(manager._controls), {})
        self.assertEqual(manager.get(first["job_id"])["status"], FAILED)
        self.assertEqual(manager.get(first["job_id"])["error_code"], "JOB_START_FAILED")

        # The resource is free again and the next queued job runs normally.
        result = manager.process_next()
        self.assertIsNotNone(result)
        self.assertEqual(result["job_id"], second["job_id"])
        self.assertEqual(result["status"], SUCCEEDED)


class QueueTests(_ManagerBase):
    def test_priority_order_and_fifo(self) -> None:
        manager = self._manager()
        low = manager.submit(["low"], priority=0)
        high = manager.submit(["high"], priority=10)
        mid = manager.submit(["mid"], priority=5)

        first = manager.process_next()
        second = manager.process_next()
        third = manager.process_next()
        self.assertEqual(first["job_id"], high["job_id"])
        self.assertEqual(second["job_id"], mid["job_id"])
        self.assertEqual(third["job_id"], low["job_id"])
        self.assertTrue(all(
            job["status"] == SUCCEEDED for job in (first, second, third)
        ))

    def test_paused_queued_job_is_not_executed_until_resumed(self) -> None:
        manager = self._manager()
        job = manager.submit(["x"])
        receipt = manager.apply_control(job["job_id"], "pause")
        self.assertTrue(receipt["changed"])
        self.assertEqual(receipt["state"], "paused")
        self.assertIsNone(manager.process_next())
        self.assertEqual(manager.get(job["job_id"])["status"], "paused")

        receipt = manager.apply_control(job["job_id"], "resume")
        self.assertEqual(receipt["state"], QUEUED)
        self.assertEqual(manager.process_next()["status"], SUCCEEDED)

    def test_cancel_queued_job_is_immediately_terminal(self) -> None:
        manager = self._manager()
        job = manager.submit(["x"])
        receipt = manager.apply_control(job["job_id"], "cancel")
        self.assertTrue(receipt["changed"])
        self.assertEqual(receipt["state"], CANCELLED)
        self.assertIsNone(manager.process_next())
        stored = manager.get(job["job_id"])
        self.assertEqual(stored["status"], CANCELLED)
        events = self.store.read_events(job["job_id"])
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["status"], CANCELLED)

    def test_control_on_terminal_job_reports_terminal(self) -> None:
        manager = self._manager()
        job = manager.submit(["x"])
        manager.process_next()
        receipt = manager.apply_control(job["job_id"], "pause")
        self.assertTrue(receipt["terminal"])
        self.assertFalse(receipt["changed"])


class LeaseTests(_ManagerBase):
    def test_concurrent_submitters_do_not_overlap_or_leak_leases(self) -> None:
        lock = threading.Lock()
        active = {"now": 0, "max": 0}
        executed: list[str] = []

        def executor(job, control):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
                executed.append(job["job_id"])
            time.sleep(0.004)
            with lock:
                active["now"] -= 1
            return {"ok": True, "returncode": 0}

        manager = self._manager(executor, lease_ttl_s=60.0)
        manager.start()
        submitted: list[dict] = []
        submit_lock = threading.Lock()

        def submit_many(offset: int) -> None:
            for i in range(12):
                job = manager.submit(
                    [f"job-{offset}-{i}"],
                    priority=(offset + i) % 4,
                    resources=[f"host:{i % 3}"],
                )
                with submit_lock:
                    submitted.append(job)

        threads = [threading.Thread(target=submit_many, args=(n,)) for n in range(4)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            # Polling every job in a tight loop (20 ms) must not starve the
            # single worker: with in-memory snapshots all 48 jobs finish well
            # within this generous bound. The deadline only bounds a hang;
            # correctness assertions below still require all 48 jobs to run
            # one-at-a-time with no leaked leases.
            # Durable per-event fsync on Windows/antivirus dominates this test
            # (48 jobs x several fsyncs can exceed 20s). 60s is a hang bound,
            # not a throughput assertion; the correctness checks below still
            # require all 48 jobs, serial execution and no leaked leases.
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                if all(
                    manager.get(job["job_id"])["status"] in (SUCCEEDED, FAILED)
                    for job in submitted
                ):
                    break
                time.sleep(0.02)
        finally:
            manager.stop()

        self.assertEqual(len(submitted), 48)
        self.assertEqual(len(set(executed)), 48)
        self.assertEqual(active["max"], 1)
        self.assertEqual(manager.leases.held(), {})
        self.assertTrue(
            all(manager.get(job["job_id"])["status"] == SUCCEEDED for job in submitted)
        )

    def test_no_two_jobs_hold_same_resource(self) -> None:
        manager = self._manager(lease_ttl_s=60.0)
        manager.leases.acquire("external", ["host:demo"])
        job = manager.submit(["x"], resources=["host:demo"])
        self.assertIsNone(manager.process_next())
        self.assertEqual(manager.get(job["job_id"])["status"], QUEUED)
        manager.leases.release("external")
        self.assertEqual(manager.process_next()["status"], SUCCEEDED)

    def test_lease_expiry_reclaims_resource(self) -> None:
        clock = {"t": 100.0}
        leases = LeaseManager(ttl_s=10.0, clock=lambda: clock["t"])
        leases.acquire("a", ["gpu:0"])
        with self.assertRaises(ConflictError):
            leases.acquire("b", ["gpu:0"])
        clock["t"] += 11.0
        lease = leases.acquire("b", ["gpu:0"])
        self.assertEqual(lease.job_id, "b")
        self.assertEqual(leases.held(), {"gpu:0": "b"})

    def test_multi_resource_acquire_is_atomic(self) -> None:
        leases = LeaseManager()
        leases.acquire("a", ["host:x"])
        with self.assertRaises(ConflictError):
            leases.acquire("b", ["host:x", "port:8080"])
        # The non-conflicting resource must not be left held by "b".
        self.assertNotIn("port:8080", leases.held())
        self.assertEqual(leases.release("a"), ["host:x"])


class SnapshotVersionTests(_ManagerBase):
    def test_get_is_memory_only_after_submit(self) -> None:
        manager = self._manager()
        job = manager.submit(["x"], resources=["host:0"])
        # Once submitted, every read must be served from the in-memory
        # snapshot: no file stat/read may reach JobStore on the hot path.
        with (
            mock.patch.object(self.store, "get", side_effect=AssertionError("disk read")),
            mock.patch.object(
                self.store, "read_result", side_effect=AssertionError("disk read")
            ),
            mock.patch.object(
                self.store, "list_jobs", side_effect=AssertionError("disk read")
            ),
        ):
            for _ in range(200):
                snapshot = manager.get(job["job_id"])
                self.assertIsNotNone(snapshot)
                self.assertEqual(snapshot["status"], QUEUED)
                self.assertEqual(snapshot["queue_position"], 1)
            self.assertEqual(manager.list_jobs()[0]["job_id"], job["job_id"])

    def test_query_jobs_since_is_incremental_and_stable(self) -> None:
        manager = self._manager()
        first = manager.submit(["first"])
        cursor = manager.version
        self.assertGreater(cursor, 0)

        jobs, version, unchanged = manager.query_jobs(since=cursor)
        self.assertEqual(jobs, [])
        self.assertEqual(version, cursor)
        self.assertTrue(unchanged)

        second = manager.submit(["second"])
        jobs, version, unchanged = manager.query_jobs(since=cursor)
        self.assertFalse(unchanged)
        self.assertGreater(version, cursor)
        self.assertEqual([job["job_id"] for job in jobs], [second["job_id"]])
        self.assertEqual(jobs[0]["version"], version)
        self.assertNotIn(first["job_id"], [job["job_id"] for job in jobs])

        # Same cursor again: the version is stable and nothing changed.
        jobs_again, version_again, unchanged_again = manager.query_jobs(since=version)
        self.assertEqual(jobs_again, [])
        self.assertEqual(version_again, version)
        self.assertTrue(unchanged_again)

    def test_query_jobs_stale_cursor_returns_all_jobs(self) -> None:
        manager = self._manager()
        manager.submit(["a"])
        manager.submit(["b"])
        jobs, version, unchanged = manager.query_jobs(since=manager.version + 1000)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(version, manager.version)
        self.assertFalse(unchanged)

    def test_query_jobs_ids_and_status_filter(self) -> None:
        manager = self._manager()
        queued = manager.submit(["q"], resources=["host:0"])
        running = manager.submit(["r"], resources=["host:0"])
        manager.process_next()  # one of them executes; the lease keeps the other queued
        all_jobs, _version, _unchanged = manager.query_jobs()
        ids = [job["job_id"] for job in all_jobs]
        self.assertEqual(set(ids), {queued["job_id"], running["job_id"]})

        only, _version, _unchanged = manager.query_jobs(ids=[queued["job_id"]])
        self.assertEqual([job["job_id"] for job in only], [queued["job_id"]])

        succeeded = manager.query_jobs(status=SUCCEEDED)
        self.assertEqual(len(succeeded[0]), 1)
        self.assertEqual(succeeded[0][0]["status"], SUCCEEDED)

    def test_next_poll_ms_tracks_queue_activity(self) -> None:
        manager = self._manager()
        self.assertEqual(manager.next_poll_ms(), 500)
        job = manager.submit(["x"])
        self.assertEqual(manager.next_poll_ms(), 50)
        manager.apply_control(job["job_id"], "pause")
        self.assertEqual(manager.next_poll_ms(), 250)

    def test_retention_sweep_forgets_memory_snapshots(self) -> None:
        manager = self._manager()
        job = manager.submit(["x"])
        self.assertEqual(manager.process_next()["status"], SUCCEEDED)
        self.assertIsNotNone(manager.get(job["job_id"]))
        self.assertEqual(self.store.sweep(retain=0), 1)
        self.assertIsNone(manager.get(job["job_id"]))
        self.assertEqual(manager.list_jobs(), [])

    def test_construction_seeds_snapshots_from_store(self) -> None:
        self.store.create(_job_record("seeded", status=QUEUED))
        manager = self._manager()
        # Constructor load means get/list_jobs never need a recovery pass and
        # never fall back to disk for a known job.
        self.assertEqual(manager.get("seeded")["status"], QUEUED)
        self.assertEqual([job["job_id"] for job in manager.list_jobs()], ["seeded"])


class RetryTests(_ManagerBase):
    def test_transient_error_retries_up_to_max_retries(self) -> None:
        calls = {"n": 0}

        def flaky(job, control):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "ok": False,
                    "returncode": 5,
                    "code": "BRIDGE_TIMEOUT",
                    "error": "timed out",
                }
            return {"ok": True, "returncode": 0}

        manager = self._manager(flaky)
        job = manager.submit(["x"], max_retries=2)
        first = manager.process_next()
        self.assertEqual(first["status"], QUEUED)
        self.assertEqual(first["attempt"], 1)
        events = self.store.read_events(job["job_id"])
        self.assertIn("retry", [e["event"] for e in events])

        second = manager.process_next()
        self.assertEqual(second["status"], SUCCEEDED)
        self.assertEqual(second["attempt"], 2)
        self.assertEqual([row["status"] for row in second["attempts"]], ["retry", "succeeded"])
        self.assertEqual(calls["n"], 2)

    def test_non_transient_error_is_not_retried(self) -> None:
        calls = {"n": 0}

        def failing(job, control):
            calls["n"] += 1
            return {
                "ok": False,
                "returncode": 4,
                "code": "VALIDATION_ERROR",
                "error": "bad attr",
            }

        manager = self._manager(failing)
        job = manager.submit(["x"], max_retries=5)
        result = manager.process_next()
        self.assertEqual(result["status"], FAILED)
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(calls["n"], 1)
        self.assertIsNone(manager.process_next())

    def test_zero_max_retries_defaults_to_single_attempt(self) -> None:
        calls = {"n": 0}

        def failing(job, control):
            calls["n"] += 1
            return {"ok": False, "returncode": 5, "code": "BRIDGE_TIMEOUT"}

        manager = self._manager(failing)
        job = manager.submit(["x"])
        self.assertEqual(manager.process_next()["status"], FAILED)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(manager.get(job["job_id"])["attempt"], 1)


class RecoveryTests(_ManagerBase):
    def test_recovery_keeps_queued_and_interrupts_running(self) -> None:
        running = self.store.create(
            _job_record("running", status="running", started_at="2026-12-09T00:00:01.000+00:00")
        )
        self.store.append_event("running", "start", {"attempt": 1})
        self.store.create(_job_record("queued", status=QUEUED))
        self.store.create(_job_record("done", status=SUCCEEDED))
        self.store.create(
            _job_record("paused-new", status="paused", started_at=None)
        )

        manager = self._manager()
        report = manager.recover()
        self.assertEqual(report["queued"], ["queued"])
        self.assertEqual(report["interrupted"], ["running"])
        self.assertEqual(report["paused"], ["paused-new"])

        interrupted = manager.get(running["job_id"])
        self.assertEqual(interrupted["status"], INTERRUPTED)
        events = self.store.read_events("running")
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["status"], INTERRUPTED)
        # Durable events written before the simulated restart survive.
        self.assertEqual(events[0]["event"], "start")

        # The queued job remains runnable after recovery.
        result = manager.process_next()
        self.assertEqual(result["job_id"], "queued")
        self.assertEqual(result["status"], SUCCEEDED)

    def test_idempotent_job_can_be_requeued_when_explicitly_allowed(self) -> None:
        self.store.create(
            _job_record(
                "idem",
                status="running",
                started_at="2026-12-09T00:00:01.000+00:00",
                idempotent=True,
                attempt=1,
                max_retries=2,
            )
        )
        manager = self._manager()
        report = manager.recover(requeue_idempotent=True)
        self.assertEqual(report["requeued"], ["idem"])
        self.assertEqual(manager.get("idem")["status"], QUEUED)
        events = self.store.read_events("idem")
        self.assertEqual(events[-1]["event"], "state")
        self.assertEqual(events[-1]["data"]["state"], "queued")

    def test_non_idempotent_job_is_interrupted_even_when_requeue_allowed(self) -> None:
        self.store.create(
            _job_record(
                "plain",
                status="running",
                started_at="2026-12-09T00:00:01.000+00:00",
                attempt=1,
                max_retries=2,
            )
        )
        manager = self._manager()
        report = manager.recover(requeue_idempotent=True)
        self.assertEqual(report["interrupted"], ["plain"])


class ControlTests(_ManagerBase):
    def test_pause_resume_cancel_running_job(self) -> None:
        started = threading.Event()

        def blocking(job, control):
            started.set()
            while True:
                if control.pause_point(where="unit"):
                    raise RuntimeError("cancelled cooperatively")
                time.sleep(0.01)

        manager = self._manager(blocking)
        manager.start()
        try:
            job = manager.submit(["block"])
            self.assertTrue(started.wait(5.0), "executor did not start")

            receipt = manager.apply_control(job["job_id"], "pause")
            self.assertEqual(receipt["state"], "paused")
            control = manager._controls[job["job_id"]]
            self.assertFalse(control.resume_event.is_set())
            self.assertEqual(manager.get(job["job_id"])["status"], "paused")

            receipt = manager.apply_control(job["job_id"], "resume")
            self.assertEqual(receipt["state"], "running")
            self.assertTrue(control.resume_event.is_set())

            receipt = manager.apply_control(job["job_id"], "cancel")
            self.assertEqual(receipt["state"], "cancelling")
            self.assertTrue(control.is_cancelled())

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if manager.get(job["job_id"])["status"] == CANCELLED:
                    break
                time.sleep(0.02)
        finally:
            manager.stop(timeout=5.0)

        stored = manager.get(job["job_id"])
        self.assertEqual(stored["status"], CANCELLED)
        events = self.store.read_events(job["job_id"])
        self.assertEqual(events[-1]["event"], "done")
        states = [e["data"]["state"] for e in events if e["event"] == "state"]
        self.assertIn("paused", states)
        self.assertIn("cancelled", states)

    def test_cancel_after_successful_work_does_not_discard_result(self) -> None:
        started = threading.Event()

        def completes_successfully(job, control):
            started.set()
            while not control.is_cancelled():
                time.sleep(0.005)
            return {"ok": True, "returncode": 0, "phase": "ok"}

        manager = self._manager(completes_successfully)
        manager.start()
        try:
            job = manager.submit(["work"])
            self.assertTrue(started.wait(5.0))
            manager.apply_control(job["job_id"], "cancel")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                stored = manager.get(job["job_id"])
                if stored["status"] in (SUCCEEDED, CANCELLED, FAILED):
                    break
                time.sleep(0.02)
        finally:
            manager.stop(timeout=5.0)

        stored = manager.get(job["job_id"])
        self.assertEqual(stored["status"], SUCCEEDED)
        self.assertEqual(stored["result"]["returncode"], 0)
        events = self.store.read_events(job["job_id"])
        self.assertEqual(events[-1]["event"], "done")
        self.assertEqual(events[-1]["data"]["status"], SUCCEEDED)
        states = [e["data"]["state"] for e in events if e["event"] == "state"]
        self.assertEqual(states[-1], SUCCEEDED)

    def test_stable_checkpoint_helper_is_noop_or_cancel_aware(self) -> None:
        from vision_cli import progress_channel

        try:
            self.assertFalse(progress_channel.checkpoint(where="no-context"))
            manager = self._manager()
            job = manager.submit(["x"])
            control = JobControl(
                job["job_id"],
                request_id=job["request_id"],
                job_store=self.store,
            )
            progress_channel.set_control_context(control)
            control.apply("cancel")
            self.assertTrue(progress_channel.checkpoint(where="cancelled"))
            self.assertEqual(progress_channel.control_state(), "cancelling")
        finally:
            progress_channel.clear_control_context()

    def test_job_control_is_resolved_as_live_tune_control(self) -> None:
        from vision_cli import progress_channel, tuning_live

        manager = self._manager()
        job = manager.submit(["x"])
        control = JobControl(
            job["job_id"],
            request_id=job["request_id"],
            job_store=self.store,
        )
        progress_channel.set_control_context(control)
        try:
            self.assertIs(tuning_live._resolve_control(None), control)
        finally:
            progress_channel.clear_control_context()
        self.assertFalse(control.is_cancelled())
        self.assertIsInstance(control.cancel_event, threading.Event)


if __name__ == "__main__":
    unittest.main()
