"""Persistent job queue, single worker, resource leases and job-level control.

The manager is deliberately small and dependency-free: an ``executor`` callback
receives ``(job_snapshot, control)`` and returns either a daemon RPC result
(``{"envelope": ..., "text": ...}``) or a summary mapping. The daemon wires it
to the existing :meth:`VcliDaemonServer.execute_cli` path so CLI dispatch is
never duplicated here.

Semantics (MVP):

* one worker executes at most one job at a time;
* the queue is priority ordered (larger ``priority`` first, FIFO within a
  priority); a job whose resources are leased by another job stays queued and
  the worker tries the next candidate;
* resource leases are string keys (``host:<name>``, ``component:<name>``,
  ``gpu:<id>``, ``port:<n>``) with a TTL; expired leases are reclaimable;
* retries happen only for explicit transient error codes and only while
  ``attempt <= max_retries`` (so ``max_retries=2`` allows up to 3 executions);
* on recovery queued jobs stay queued, started jobs become ``interrupted``,
  and an explicitly idempotent job may be requeued when allowed.
"""

from __future__ import annotations

import heapq
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from . import progress_channel
from .errors import CliError, ConflictError, UsageError
from .job_store import JobStore, validate_job_id

# ---- status vocabulary ---------------------------------------------------
QUEUED = "queued"
RUNNING = "running"
PAUSED = "paused"
CANCELLING = "cancelling"
CANCELLED = "cancelled"
SUCCEEDED = "succeeded"
FAILED = "failed"
INTERRUPTED = "interrupted"

TERMINAL_STATUSES = frozenset({CANCELLED, SUCCEEDED, FAILED, INTERRUPTED})
ACTIVE_STATUSES = frozenset({QUEUED, RUNNING, PAUSED, CANCELLING})

# Error codes that are safe to retry automatically. Anything else is terminal;
# callers must opt in explicitly via ``max_retries`` and one of these codes.
DEFAULT_TRANSIENT_ERROR_CODES = frozenset({
    "BRIDGE_NOT_FOUND",
    "BRIDGE_START_FAILED",
    "BRIDGE_TIMEOUT",
    "BRIDGE_CRASHED",
    "BRIDGE_INVALID_JSON",
    "HOST_BUSY",
    "HOST_UNAVAILABLE",
    "TEMPORARY_UNAVAILABLE",
    "TIMEOUT",
    "RATE_LIMITED",
    "ECONNRESET",
    "ECONNREFUSED",
    "NETWORK_ERROR",
})


def _utc_iso(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return moment.isoformat(timespec="milliseconds")


def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise UsageError(f"{field} 必须是整数")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"{field} 必须是整数: {value!r}") from exc


def _normalize_resources(resources: Iterable[str] | None) -> list[str]:
    out: list[str] = []
    for raw in resources or []:
        text = str(raw or "").strip()
        if not text:
            raise UsageError("resource 不能为空")
        if text not in out:
            out.append(text)
    return out


def _error_code(summary: Mapping[str, Any]) -> str:
    code = summary.get("code") or summary.get("error_code")
    if code:
        return str(code)
    data = summary.get("data")
    if isinstance(data, Mapping) and data.get("code"):
        return str(data["code"])
    return ""


def _normalize_result(raw: Any) -> dict[str, Any]:
    """Reduce an executor return value to a durable result summary."""
    if isinstance(raw, Mapping) and isinstance(raw.get("envelope"), Mapping):
        env = dict(raw["envelope"])
    elif isinstance(raw, Mapping):
        env = dict(raw)
    else:
        env = {}
    data = env.get("data")
    data_keys = sorted(str(k) for k in data.keys()) if isinstance(data, Mapping) else []
    summary: dict[str, Any] = {
        "ok": bool(env.get("ok")),
        "returncode": _safe_int(env.get("returncode"), 0),
        "operation": env.get("operation"),
        "phase": env.get("phase"),
        "error": env.get("error"),
        "data_keys": data_keys,
    }
    if env.get("code") is not None:
        summary["code"] = str(env.get("code"))
    if env.get("retryable") is not None:
        summary["retryable"] = bool(env.get("retryable"))
    if env.get("partial") is not None:
        summary["partial"] = bool(env.get("partial"))
    return summary


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Resource leases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourceLease:
    job_id: str
    resources: tuple[str, ...]
    acquired_at: str
    expires_at: str | None
    expires_epoch: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "resources": list(self.resources),
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "expires_epoch": self.expires_epoch,
        }


class LeaseManager:
    """Atomic multi-resource leases with TTL expiry."""

    def __init__(self, *, ttl_s: float = 3600.0, clock: Callable[[], float] = time.time) -> None:
        self.ttl_s = max(0.0, float(ttl_s))
        self._clock = clock
        self._lock = threading.RLock()
        self._leases: dict[str, ResourceLease] = {}

    def _purge_expired_locked(self, now: float) -> None:
        for key, lease in list(self._leases.items()):
            if lease.expires_epoch is not None and lease.expires_epoch <= now:
                # No two jobs may hold the same resource; an expired lease is
                # no longer considered held (single-worker MVP).
                del self._leases[key]

    def acquire(
        self,
        job_id: str,
        resources: Iterable[str],
        *,
        ttl_s: float | None = None,
    ) -> ResourceLease:
        """Acquire all ``resources`` atomically or raise :class:`ConflictError`."""
        wanted = _normalize_resources(resources)
        ttl = self.ttl_s if ttl_s is None else max(0.0, float(ttl_s))
        now = float(self._clock())
        with self._lock:
            self._purge_expired_locked(now)
            conflicts = sorted(
                key
                for key in wanted
                if key in self._leases and self._leases[key].job_id != str(job_id)
            )
            if conflicts:
                raise ConflictError(
                    f"资源已被其他 job 占用: {', '.join(conflicts)}",
                    details={
                        "resources": conflicts,
                        "holders": {
                            key: self._leases[key].job_id for key in conflicts
                        },
                    },
                )
            # Replace any prior lease held by this job with the new set.
            for key, lease in list(self._leases.items()):
                if lease.job_id == str(job_id) and key not in wanted:
                    del self._leases[key]
            expires_epoch = (now + ttl) if ttl > 0 else None
            lease = ResourceLease(
                job_id=str(job_id),
                resources=tuple(wanted),
                acquired_at=_utc_iso(now),
                expires_at=_utc_iso(expires_epoch) if expires_epoch is not None else None,
                expires_epoch=expires_epoch,
            )
            for key in wanted:
                self._leases[key] = lease
            return lease

    def release(self, job_id: str) -> list[str]:
        """Release every resource held by ``job_id``; returns the released keys."""
        jid = str(job_id)
        with self._lock:
            released = [key for key, lease in self._leases.items() if lease.job_id == jid]
            for key in released:
                del self._leases[key]
            return sorted(released)

    def get(self, job_id: str) -> ResourceLease | None:
        jid = str(job_id)
        with self._lock:
            self._purge_expired_locked(float(self._clock()))
            for lease in self._leases.values():
                if lease.job_id == jid:
                    return lease
            return None

    def held(self) -> dict[str, str]:
        """Map resource key -> owning job id (expired leases purged first)."""
        with self._lock:
            self._purge_expired_locked(float(self._clock()))
            return {key: lease.job_id for key, lease in self._leases.items()}


# ---------------------------------------------------------------------------
# Job control
# ---------------------------------------------------------------------------


class JobControl(progress_channel.RequestControl):
    """Request control that also persists job ``state`` events.

    The cooperative checkpoint API (``pause_point`` / ``cancel_event`` /
    ``resume_event``) is inherited unchanged, so ``tuning_live`` and other
    long-running handlers work without modification: they resolve the
    thread-local control context set by ``execute_cli``.
    """

    def __init__(
        self,
        job_id: str,
        *,
        request_id: str | None = None,
        job_store: JobStore | None = None,
        event_bus: Any | None = None,
    ) -> None:
        self.job_id = str(job_id)
        super().__init__(request_id or self.job_id, event_bus=None)
        self._job_store = job_store
        self._event_bus = event_bus
        self._request_id = str(request_id or self.job_id)

    def _publish_state(self, state: str) -> None:  # noqa: D401 - parent hook
        if self._event_bus is not None:
            try:
                self._event_bus.publish(
                    self._request_id, "state", {"state": state, "job_id": self.job_id}
                )
            except Exception:  # pragma: no cover - telemetry only
                pass
        if self._job_store is not None:
            try:
                self._job_store.append_event(
                    self.job_id, "state", {"state": state, "job_id": self.job_id}
                )
            except Exception:  # pragma: no cover - telemetry only
                pass


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class JobManager:
    """Persistent priority queue + single worker + resource leases."""

    def __init__(
        self,
        store: JobStore,
        executor: Callable[[dict[str, Any], JobControl], Any],
        *,
        event_bus: Any | None = None,
        lease_ttl_s: float = 3600.0,
        transient_error_codes: Iterable[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.executor = executor
        # Retention sweeps delete terminal job directories; mirror that by
        # dropping the now-orphaned in-memory snapshots.
        self.store.on_removed = self._forget_snapshots
        self.event_bus = event_bus
        self.lease_ttl_s = max(0.0, float(lease_ttl_s))
        from .error_codes import canonical

        self._canonical_code = canonical
        source_codes = (
            DEFAULT_TRANSIENT_ERROR_CODES
            if transient_error_codes is None
            else {str(item) for item in transient_error_codes}
        )
        # Normalise both sides so a legacy lowercase code still matches.
        self.transient_error_codes = frozenset(
            canonical(code) or str(code) for code in source_codes
        )
        self._clock = clock
        self._wall_clock = wall_clock
        self.leases = LeaseManager(ttl_s=self.lease_ttl_s, clock=wall_clock)
        self._cond = threading.Condition(threading.RLock())
        # Serializes durable writes with their snapshot mirror. Readers never
        # take this lock, so slow fsyncs cannot starve status polling.
        self._write_lock = threading.RLock()
        self._heap: list[tuple[int, str, str]] = []
        self._last_submit_epoch: float = 0.0
        self._enqueued: set[str] = set()
        self._controls: dict[str, JobControl] = {}
        self._running_id: str | None = None
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._recovery: dict[str, Any] = {}
        # In-memory authoritative snapshots. ``JobStore`` stays the durable
        # recovery source, but reads never touch it: polling clients hit these
        # dicts under ``_cond`` (memory only, no file I/O). Every mutation
        # bumps a process-wide monotonic version so clients can request an
        # incremental diff with ``since``.
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._job_versions: dict[str, int] = {}
        self._queue_positions: dict[str, int] = {}
        # Seed the counter from wall time so a client cursor from a previous
        # daemon process is always smaller than every version after a restart;
        # such a cursor is then treated as stale and receives a full snapshot.
        self._version = max(0, int(float(self._wall_clock()) * 1000))
        self._load_snapshots()

    # ---- in-memory snapshots --------------------------------------------
    def _set_snapshot_locked(self, job_id: str, data: Mapping[str, Any]) -> int:
        """Install a copy-on-write snapshot and bump the global version.

        Callers must hold ``self._cond``. Snapshots are never mutated in
        place: a new dict is installed so a concurrent reader holding the
        previous reference always sees a consistent record.
        """
        snapshot = dict(data)
        snapshot["job_id"] = job_id
        # ``version`` is derived metadata, never persisted to job.json.
        snapshot.pop("version", None)
        self._snapshots[job_id] = snapshot
        self._version += 1
        self._job_versions[job_id] = self._version
        return self._version

    def _snapshot_copy(self, job_id: str) -> dict[str, Any] | None:
        """Return a copy of the in-memory snapshot (no disk I/O)."""
        with self._cond:
            snapshot = self._snapshots.get(job_id)
            return dict(snapshot) if snapshot is not None else None

    def _load_one_snapshot(self, job_id: str) -> dict[str, Any] | None:
        """Lazily load one job from disk (miss path only)."""
        data = self.store.get(job_id)
        if data is None:
            return None
        snapshot = dict(data)
        if (
            str(snapshot.get("status")) in TERMINAL_STATUSES
            and snapshot.get("result") is None
        ):
            result = self.store.read_result(job_id)
            if result is not None:
                snapshot["result"] = result
        with self._cond:
            existing = self._snapshots.get(job_id)
            if existing is not None:
                return dict(existing)
            self._set_snapshot_locked(job_id, snapshot)
            return dict(snapshot)

    def _load_snapshots(self) -> None:
        """Seed the in-memory snapshots from the durable store (startup).

        Reads happen before taking the lock. This is the only bulk disk read;
        afterwards ``get`` / ``list_jobs`` are memory-only.
        """
        try:
            jobs = self.store.list_jobs()
        except Exception:  # pragma: no cover - recovery is best effort
            jobs = []
        prepared: list[dict[str, Any]] = []
        for job in jobs:
            job_id = str(job.get("job_id") or "")
            if not job_id:
                continue
            try:
                validate_job_id(job_id)
            except UsageError:
                continue
            snapshot = dict(job)
            if (
                str(snapshot.get("status")) in TERMINAL_STATUSES
                and snapshot.get("result") is None
            ):
                # Old/legacy records may keep the terminal result only in
                # result.json; fold it in once so reads stay disk-free.
                try:
                    result = self.store.read_result(job_id)
                except Exception:
                    result = None
                if result is not None:
                    snapshot["result"] = result
            prepared.append(snapshot)
        with self._cond:
            for snapshot in prepared:
                job_id = str(snapshot["job_id"])
                if job_id in self._snapshots:
                    continue
                self._set_snapshot_locked(job_id, snapshot)

    def _update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        """Persist ``fields`` then mirror them into the in-memory snapshot.

        ``_write_lock`` keeps the durable commit order and the snapshot
        install order identical, so concurrent control/worker writes cannot
        leave an older record in memory.
        """
        with self._write_lock:
            current = self.store.update(job_id, **fields)
            with self._cond:
                base = self._snapshots.get(job_id)
                merged = dict(base) if base is not None else dict(current)
                merged.update(fields)
                merged["job_id"] = job_id
                self._set_snapshot_locked(job_id, merged)
                return dict(merged)

    def _finalize_job(
        self,
        job_id: str,
        fields: Mapping[str, Any],
        events: Iterable[tuple[str, Any]],
    ) -> dict[str, Any]:
        """Durably finalize a job, then mirror the terminal fields in memory."""
        with self._write_lock:
            updated = self.store.finalize(job_id, fields, events)
            with self._cond:
                base = self._snapshots.get(job_id)
                merged = dict(base) if base is not None else dict(updated)
                merged.update(fields)
                merged["job_id"] = job_id
                self._set_snapshot_locked(job_id, merged)
                return dict(merged)

    def _forget_snapshots(self, job_ids: Iterable[str]) -> None:
        """Drop snapshots whose durable directories were swept by retention."""
        removed: set[str] = set()
        with self._cond:
            for raw in job_ids:
                jid = str(raw)
                if self._snapshots.pop(jid, None) is not None:
                    removed.add(jid)
                self._job_versions.pop(jid, None)
                self._queue_positions.pop(jid, None)
            if removed:
                self._enqueued.difference_update(removed)
                self._heap = [item for item in self._heap if item[2] not in removed]
                heapq.heapify(self._heap)
                self._recompute_queue_positions_locked()

    def _recompute_queue_positions_locked(self) -> None:
        """Refresh the O(1) queue-position map after a heap mutation."""
        positions: dict[str, int] = {}
        for index, item in enumerate(sorted(self._heap)):
            positions[item[2]] = index + 1
        self._queue_positions = positions

    # ---- submission ------------------------------------------------------
    def submit(
        self,
        argv: Iterable[str],
        *,
        priority: int = 0,
        resources: Iterable[str] | None = None,
        max_retries: int = 0,
        request_id: str | None = None,
        operation: str | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        """Persist and enqueue a new job; returns the created snapshot."""
        args = [str(item) for item in argv]
        if not args:
            raise UsageError("job argv 不能为空")
        prio = _as_int(priority, "priority")
        retries = _as_int(max_retries, "max_retries")
        if retries < 0:
            raise UsageError("max_retries 不能为负数")
        wanted = _normalize_resources(resources)
        rid = str(request_id).strip() if request_id is not None else uuid.uuid4().hex
        if request_id is not None:
            from .event_bus import validate_request_id

            rid = validate_request_id(rid)
        job_id = uuid.uuid4().hex
        with self._cond:
            submit_epoch = time.time()
            # ``created_at`` is millisecond precision; guarantee monotonically
            # increasing timestamps so same-millisecond submissions keep FIFO
            # order instead of being tie-broken by random UUID.
            if submit_epoch <= self._last_submit_epoch:
                submit_epoch = self._last_submit_epoch + 0.001
            self._last_submit_epoch = submit_epoch
        now = _utc_iso(submit_epoch)
        job: dict[str, Any] = {
            "job_id": job_id,
            "request_id": rid,
            "argv": args,
            "operation": operation,
            "status": QUEUED,
            "priority": prio,
            "resources": wanted,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "pid": None,
            "lease": None,
            "max_retries": retries,
            "attempt": 0,
            "attempts": [],
            "idempotent": bool(idempotent),
            "error_code": None,
            "error": None,
            "result": None,
        }
        self.store.create(job)
        self.store.append_event(
            job_id,
            "queued",
            {"priority": prio, "resources": wanted, "request_id": rid},
        )
        with self._cond:
            version = self._set_snapshot_locked(job_id, job)
        self._push(job_id, prio, now)
        return {**job, "version": version}

    def _push(self, job_id: str, priority: int, created_at: str) -> None:
        with self._cond:
            if job_id in self._enqueued:
                return
            heapq.heappush(self._heap, (-int(priority), str(created_at), job_id))
            self._enqueued.add(job_id)
            self._recompute_queue_positions_locked()
            self._cond.notify_all()

    # ---- reads -----------------------------------------------------------
    def get(self, job_id: str) -> dict[str, Any] | None:
        """Return an in-memory job snapshot with live control/queue metadata.

        The hot path performs **no disk I/O**: jobs are seeded from the store
        once at construction/recovery and then updated in place. Invalid ids
        raise :class:`UsageError`; unknown ids return ``None``.
        """
        jid = validate_job_id(job_id)  # invalid ids are a caller error
        with self._cond:
            snapshot = self._snapshots.get(jid)
            job = dict(snapshot) if snapshot is not None else None
            if job is not None:
                version = self._job_versions.get(jid)
                control = self._controls.get(jid)
                control_state = control.state if control is not None else None
                queue_position = (
                    self._queue_positions.get(jid)
                    if str(job.get("status")) == QUEUED
                    else None
                )
        if job is None:
            # Defensive miss path (snapshot not seeded); at most one read.
            job = self._load_one_snapshot(jid)
            if job is None:
                return None
            with self._cond:
                version = self._job_versions.get(jid)
                control = self._controls.get(jid)
                control_state = control.state if control is not None else None
                queue_position = (
                    self._queue_positions.get(jid)
                    if str(job.get("status")) == QUEUED
                    else None
                )
        if control_state is not None:
            job["control_state"] = control_state
        job["queue_position"] = queue_position
        job["last_seq"] = self.store.last_seq(jid)
        job["version"] = version
        return job

    def query_jobs(
        self,
        *,
        status: str | None = None,
        ids: Iterable[str] | None = None,
        since: int | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Return ``(jobs, version, unchanged)`` from the in-memory snapshots.

        ``since`` filters to jobs whose snapshot version is strictly greater;
        a cursor ahead of the current version (for example from a previous
        daemon process) is treated as stale and returns every job. ``ids``
        narrows the result to the requested job ids. ``unchanged`` is true
        only when a ``since`` cursor was supplied, it is not stale, and no job
        changed after it (before ``ids``/``status`` filtering).
        """
        wanted_ids = {str(item) for item in ids} if ids is not None else None
        with self._cond:
            version = self._version
            stale = since is not None and int(since) > version
            changed_any = False
            rows: list[dict[str, Any]] = []
            for jid, snapshot in self._snapshots.items():
                job_version = self._job_versions.get(jid, 0)
                if since is not None and not stale and job_version <= int(since):
                    continue
                changed_any = True
                if wanted_ids is not None and jid not in wanted_ids:
                    continue
                if status and str(snapshot.get("status")) != str(status):
                    continue
                row = dict(snapshot)
                row["version"] = job_version
                rows.append(row)
        rows.sort(key=lambda job: str(job.get("created_at") or ""), reverse=True)
        if limit is not None:
            rows = rows[: max(0, int(limit))]
        unchanged = bool(since is not None and not stale and not changed_any)
        return rows, version, unchanged

    def list_jobs(
        self,
        *,
        status: str | None = None,
        limit: int | None = None,
        ids: Iterable[str] | None = None,
        since: int | None = None,
    ) -> list[dict[str, Any]]:
        jobs, _version, _unchanged = self.query_jobs(
            status=status, ids=ids, since=since, limit=limit
        )
        return jobs

    @property
    def version(self) -> int:
        """Current monotonic snapshot version (bumped by every mutation)."""
        with self._cond:
            return self._version

    def next_poll_ms(self, jobs: Iterable[Mapping[str, Any]] | None = None) -> int:
        """Advisory client poll interval (50-500 ms) based on queue activity."""
        if jobs is None:
            with self._cond:
                statuses = [str(snap.get("status")) for snap in self._snapshots.values()]
        else:
            statuses = [str(job.get("status")) for job in jobs]
        if any(status in (QUEUED, RUNNING, CANCELLING) for status in statuses):
            return 50
        if any(status == PAUSED for status in statuses):
            return 250
        return 500

    def active_jobs(self) -> list[dict[str, Any]]:
        return [job for job in self.list_jobs() if str(job.get("status")) in ACTIVE_STATUSES]

    # ---- control ---------------------------------------------------------
    def apply_control(self, job_id: str, action: str) -> dict[str, Any]:
        """Apply ``pause`` / ``resume`` / ``cancel``; returns a receipt."""
        action = str(action or "").strip().lower()
        if action not in ("pause", "resume", "cancel"):
            raise UsageError("action 必须为 pause / resume / cancel")
        validate_job_id(job_id)
        return getattr(self, f"_{action}_job")(job_id)

    def _current(self, job_id: str) -> dict[str, Any]:
        job = self._snapshot_copy(job_id)
        if job is None:
            job = self._load_one_snapshot(job_id)
        if job is None:
            raise UsageError(f"未找到 job: {job_id}")
        return job

    def _get_control(self, job_id: str) -> JobControl | None:
        with self._cond:
            return self._controls.get(job_id)

    def _append_state(self, job_id: str, state: str, **fields: Any) -> None:
        payload = {"state": state}
        payload.update(fields)
        self.store.append_event(job_id, "state", payload)

    def _pause_job(self, job_id: str) -> dict[str, Any]:
        job = self._current(job_id)
        status = str(job.get("status"))
        if status in TERMINAL_STATUSES:
            return {"changed": False, "terminal": True, "state": status, "action": "pause"}
        if status == PAUSED:
            return {"changed": False, "terminal": False, "state": status, "action": "pause"}
        if status == CANCELLING:
            return {"changed": False, "terminal": False, "state": status, "action": "pause"}
        if status == QUEUED:
            self._update_job(job_id, status=PAUSED, paused_from=QUEUED, updated_at=_utc_iso())
            self._append_state(job_id, "paused", previous=QUEUED)
            return {"changed": True, "terminal": False, "state": PAUSED, "action": "pause"}
        control = self._get_control(job_id)
        if control is not None:
            control.apply("pause")
        else:
            self._append_state(job_id, "paused")
        self._update_job(job_id, status=PAUSED, updated_at=_utc_iso())
        return {"changed": True, "terminal": False, "state": PAUSED, "action": "pause"}

    def _resume_job(self, job_id: str) -> dict[str, Any]:
        job = self._current(job_id)
        status = str(job.get("status"))
        if status in TERMINAL_STATUSES:
            return {"changed": False, "terminal": True, "state": status, "action": "resume"}
        if status != PAUSED:
            return {"changed": False, "terminal": False, "state": status, "action": "resume"}
        if not job.get("started_at") and job.get("paused_from") == QUEUED:
            # Paused before execution: put it back into the persistent queue.
            self._update_job(
                job_id,
                status=QUEUED,
                paused_from=None,
                updated_at=_utc_iso(),
            )
            self._append_state(job_id, "resumed", next=QUEUED)
            self._push(job_id, _safe_int(job.get("priority"), 0), str(job.get("created_at") or ""))
            return {"changed": True, "terminal": False, "state": QUEUED, "action": "resume"}
        control = self._get_control(job_id)
        if control is not None:
            control.apply("resume")
        else:
            self._append_state(job_id, "resumed", next=RUNNING)
        self._update_job(job_id, status=RUNNING, updated_at=_utc_iso())
        return {"changed": True, "terminal": False, "state": RUNNING, "action": "resume"}

    def _cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self._current(job_id)
        status = str(job.get("status"))
        if status in TERMINAL_STATUSES:
            return {"changed": False, "terminal": True, "state": status, "action": "cancel"}
        if status == CANCELLING:
            return {"changed": False, "terminal": False, "state": status, "action": "cancel"}
        if status in (QUEUED, PAUSED) and not job.get("started_at"):
            self._finalize_cancelled(job_id, reason="cancelled_before_start", attempt=0)
            return {"changed": True, "terminal": False, "state": CANCELLED, "action": "cancel"}
        control = self._get_control(job_id)
        if control is not None:
            control.apply("cancel")
        else:
            self._append_state(job_id, "cancelling")
        self._update_job(job_id, status=CANCELLING, updated_at=_utc_iso())
        return {"changed": True, "terminal": False, "state": CANCELLING, "action": "cancel"}

    def _finalize_cancelled(
        self,
        job_id: str,
        *,
        reason: str,
        attempt: int,
        attempts: list[dict[str, Any]] | None = None,
    ) -> None:
        now = _utc_iso()
        summary = {
            "ok": False,
            "returncode": 130,
            "phase": "cancelled",
            "status": CANCELLED,
            "error": reason,
            "code": "JOB_CANCELLED",
            "attempt": attempt,
            "finished_at": now,
        }
        self.store.write_result(job_id, summary)
        events: list[tuple[str, Any]] = []
        last = self.store.last_event(job_id)
        already_cancelled = (
            last is not None
            and str(last.get("event")) == "state"
            and isinstance(last.get("data"), Mapping)
            and last["data"].get("state") == CANCELLED
        )
        if not already_cancelled:
            events.append(("state", {"state": CANCELLED, "reason": reason}))
        events.append(
            ("done", {"ok": False, "status": CANCELLED, "returncode": 130, "reason": reason})
        )
        fields: dict[str, Any] = {
            "status": CANCELLED,
            "finished_at": now,
            "result": summary,
            "lease": None,
            "error": reason,
            "error_code": "JOB_CANCELLED",
            "updated_at": now,
        }
        if attempts is not None:
            fields["attempts"] = attempts
        self._finalize_job(job_id, fields, events)

    # ---- worker ----------------------------------------------------------
    def start(self) -> None:
        """Start the single background worker (idempotent)."""
        with self._cond:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop.clear()
            worker = threading.Thread(
                target=self._worker_loop, name="vcli-job-worker", daemon=True
            )
            self._worker = worker
            worker.start()

    def stop(self, *, timeout: float = 5.0, cancel_running: bool = True) -> None:
        """Stop the worker; optionally request cancellation of the running job."""
        self._stop.set()
        if cancel_running:
            with self._cond:
                controls = list(self._controls.values())
            for control in controls:
                try:
                    control.apply("cancel")
                except Exception:  # pragma: no cover - best effort
                    pass
        with self._cond:
            self._cond.notify_all()
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=max(0.0, float(timeout)))
        self._worker = None

    def process_next(self, *, block: bool = False, timeout: float = 0.5) -> dict[str, Any] | None:
        """Claim and execute one queued job synchronously (tests / manual drain).

        Raises ``RuntimeError`` if the background worker is already running.
        Returns the updated job snapshot, or ``None`` when nothing was runnable.
        """
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            raise RuntimeError("background worker is running; use submit/start instead")
        claimed = self._claim_next(block=block, timeout=timeout)
        if claimed is None:
            return None
        self._execute_claimed(*claimed)
        return self.get(claimed[0]["job_id"])

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            claimed = self._claim_next(block=True, timeout=0.2)
            if claimed is None:
                continue
            try:
                self._execute_claimed(*claimed)
            except Exception:  # pragma: no cover - one bad job must not kill worker
                continue

    def _claim_next(
        self, *, block: bool, timeout: float
    ) -> tuple[dict[str, Any], ResourceLease] | None:
        deadline = self._clock() + max(0.0, float(timeout))
        while True:
            with self._cond:
                if self._stop.is_set():
                    return None
                if self._running_id is None:
                    claimed = self._try_claim_locked()
                    if claimed is not None:
                        return claimed
                if not block:
                    return None
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return None
                self._cond.wait(max(0.01, min(0.2, remaining)))

    def _try_claim_locked(self) -> tuple[dict[str, Any], ResourceLease] | None:
        deferred: list[tuple[int, str, str]] = []
        selected: tuple[dict[str, Any], ResourceLease] | None = None
        while self._heap:
            item = heapq.heappop(self._heap)
            job_id = item[2]
            self._enqueued.discard(job_id)
            # Memory-only check: the heap is only mutated under ``_cond`` and
            # snapshots are copy-on-write, so no disk read is needed here.
            job = self._snapshots.get(job_id)
            if job is None or str(job.get("status")) != QUEUED:
                # Paused/cancelled/removed while queued: drop the heap entry.
                continue
            try:
                lease = self.leases.acquire(
                    job_id,
                    job.get("resources") or [],
                    ttl_s=self.lease_ttl_s,
                )
            except ConflictError:
                deferred.append(item)
                continue
            selected = (dict(job), lease)
            break
        for item in deferred:
            heapq.heappush(self._heap, item)
            self._enqueued.add(item[2])
        self._recompute_queue_positions_locked()
        if selected is not None:
            self._running_id = str(selected[0]["job_id"])
        return selected

    def _execute_claimed(self, job: dict[str, Any], lease: ResourceLease) -> None:
        job_id = str(job["job_id"])

        # A pause/cancel may have landed between the heap claim and execution.
        # Re-check the in-memory snapshot (no disk I/O) before flipping the
        # persisted status to ``running``.
        current = self._snapshot_copy(job_id)
        if current is None or str(current.get("status")) != QUEUED:
            self.leases.release(job_id)
            with self._cond:
                if self._running_id == job_id:
                    self._running_id = None
                self._cond.notify_all()
            return
        job = current
        attempt = _safe_int(job.get("attempt"), 0) + 1
        started_at = _utc_iso()
        control = JobControl(
            job_id,
            request_id=str(job.get("request_id") or job_id),
            job_store=self.store,
            event_bus=self.event_bus,
        )
        with self._cond:
            self._controls[job_id] = control
        attempts = list(job.get("attempts") or [])
        attempts.append(
            {"attempt": attempt, "started_at": started_at, "status": RUNNING}
        )
        try:
            self._update_job(
                job_id,
                status=RUNNING,
                started_at=job.get("started_at") or started_at,
                pid=os.getpid(),
                attempt=attempt,
                attempts=attempts,
                lease=lease.to_dict(),
                updated_at=started_at,
            )
            self.store.append_event(
                job_id,
                "start",
                {"attempt": attempt, "pid": os.getpid(), "resources": list(lease.resources)},
            )
            control.mark_running()
        except BaseException:
            # A start-phase failure must not leak the running slot, the resource
            # lease or the control handle: ``_claim_next`` only claims while
            # ``_running_id`` is ``None``, so a stale id would stall the queue.
            try:
                control.finish()
            except Exception:  # pragma: no cover - defensive
                pass
            with self._cond:
                self._controls.pop(job_id, None)
                if self._running_id == job_id:
                    self._running_id = None
                self._cond.notify_all()
            self.leases.release(job_id)
            try:
                self._finalize_job(
                    job_id,
                    {
                        "status": FAILED,
                        "attempt": attempt,
                        "attempts": attempts,
                        "error_code": "JOB_START_FAILED",
                        "error": "任务启动阶段失败",
                        "finished_at": _utc_iso(),
                    },
                    [
                        (
                            "error",
                            {
                                "returncode": 5,
                                "error": "任务启动阶段失败",
                                "code": "JOB_START_FAILED",
                            },
                        ),
                        (
                            "done",
                            {
                                "ok": False,
                                "status": FAILED,
                                "returncode": 5,
                                "attempt": attempt,
                            },
                        ),
                    ],
                )
            except Exception:  # pragma: no cover - persistence may be the failure
                pass
            raise

        summary: dict[str, Any]
        try:
            raw = self.executor(dict(job), control)
            summary = _normalize_result(raw)
        except CliError as exc:
            summary = {
                "ok": False,
                "returncode": int(getattr(exc, "returncode", 5)),
                "phase": getattr(exc, "phase", "runtime"),
                "error": str(exc),
                "code": getattr(exc, "code", None) or type(exc).__name__,
            }
        except Exception as exc:  # noqa: BLE001 - one bad job becomes a failure
            summary = {
                "ok": False,
                "returncode": 5,
                "phase": "internal",
                "error": f"{type(exc).__name__}: {exc}",
                "code": "INTERNAL_ERROR",
            }
        finally:
            try:
                control.finish()
            except Exception:  # pragma: no cover - defensive
                pass
            with self._cond:
                self._controls.pop(job_id, None)
            released = self.leases.release(job_id)
            with self._cond:
                if self._running_id == job_id:
                    self._running_id = None
                self._cond.notify_all()
            if released:
                self.store.append_event(
                    job_id, "lease", {"released": released}
                )

        returncode = _safe_int(summary.get("returncode"), 0)
        # A cancel that lands after the handler already completed successfully
        # must not discard a real result: successful work wins the race.
        # Handlers that honor cancellation return rc 130 / a cancel code; those
        # that fail after a cancel request are also recorded as cancelled.
        cancelled = (
            summary.get("code") in ("TUNE_CANCELLED", "JOB_CANCELLED")
            or returncode == 130
            or (control.is_cancelled() and returncode != 0)
        )
        finished_at = _utc_iso()
        attempts[-1] = {
            **attempts[-1],
            "finished_at": finished_at,
            "returncode": returncode,
            "status": CANCELLED if cancelled else ("ok" if returncode == 0 else FAILED),
            "error_code": summary.get("code"),
        }

        if cancelled:
            attempts[-1]["status"] = CANCELLED
            self._finalize_cancelled(
                job_id,
                reason="control_cancel",
                attempt=attempt,
                attempts=attempts,
            )
            return

        if returncode != 0:
            code = _error_code(summary)
            max_retries = _safe_int(job.get("max_retries"), 0)
            if self._canonical_code(code) in self.transient_error_codes and attempt <= max_retries:
                retry_at = _utc_iso()
                attempts[-1]["status"] = "retry"
                self.store.append_event(
                    job_id,
                    "retry",
                    {
                        "attempt": attempt,
                        "returncode": returncode,
                        "code": code,
                        "error": summary.get("error"),
                        "max_retries": max_retries,
                    },
                )
                self._update_job(
                    job_id,
                    status=QUEUED,
                    attempts=attempts,
                    error_code=code,
                    error=summary.get("error"),
                    lease=None,
                    updated_at=retry_at,
                )
                self._push(
                    job_id,
                    _safe_int(job.get("priority"), 0),
                    str(job.get("created_at") or retry_at),
                )
                return

        status = SUCCEEDED if returncode == 0 else FAILED
        result = {
            **summary,
            "status": status,
            "attempt": attempt,
            "finished_at": finished_at,
        }
        self.store.write_result(job_id, result)
        attempts[-1]["status"] = status
        events: list[tuple[str, Any]] = []
        if not cancelled and control.is_cancelled():
            # A late cancel arrived but the handler completed successfully.
            # Keep the terminal state unambiguous for the durable tail.
            events.append(
                ("state", {"state": status, "reason": "completed_after_cancel"})
            )
        events.append(
            (
                "result",
                {
                    "ok": status == SUCCEEDED,
                    "status": status,
                    "returncode": returncode,
                    "operation": summary.get("operation"),
                    "phase": summary.get("phase"),
                    "attempt": attempt,
                },
            )
        )
        if status == FAILED:
            events.append(
                (
                    "error",
                    {
                        "returncode": returncode,
                        "error": summary.get("error"),
                        "code": _error_code(summary),
                    },
                )
            )
        events.append(
            (
                "done",
                {
                    "ok": status == SUCCEEDED,
                    "status": status,
                    "returncode": returncode,
                    "attempt": attempt,
                },
            )
        )
        self._finalize_job(
            job_id,
            {
                "status": status,
                "finished_at": finished_at,
                "operation": summary.get("operation") or job.get("operation"),
                "attempts": attempts,
                "result": result,
                "lease": None,
                "error_code": _error_code(summary) if status == FAILED else None,
                "error": summary.get("error") if status == FAILED else None,
                "updated_at": finished_at,
            },
            events,
        )

    # ---- recovery --------------------------------------------------------
    def recover(
        self, *, requeue_idempotent: bool = False
    ) -> dict[str, Any]:
        """Reconcile persisted jobs after a daemon restart.

        * ``queued`` jobs are re-enqueued and keep running later;
        * started jobs (``running`` / ``cancelling`` / started ``paused``) are
          marked ``interrupted`` with a durable ``state`` + ``done`` pair;
        * started idempotent jobs are requeued only when
          ``requeue_idempotent=True`` and retry budget remains;
        * ``paused`` jobs that never started stay paused.
        """
        queued: list[str] = []
        interrupted: list[str] = []
        requeued: list[str] = []
        paused: list[str] = []
        for job in self.store.list_jobs():
            job_id = str(job.get("job_id") or "")
            if not job_id:
                continue
            try:
                validate_job_id(job_id)
            except UsageError:
                continue
            with self._cond:
                if job_id not in self._snapshots:
                    # Seed snapshots for records created after construction.
                    self._set_snapshot_locked(job_id, job)
            status = str(job.get("status"))
            started = bool(job.get("started_at"))
            if status == QUEUED:
                self._update_job(job_id, lease=None, updated_at=_utc_iso())
                queued.append(job_id)
                self._push(
                    job_id,
                    _safe_int(job.get("priority"), 0),
                    str(job.get("created_at") or _utc_iso()),
                )
                continue
            if status == PAUSED and not started:
                paused.append(job_id)
                self._update_job(job_id, lease=None, updated_at=_utc_iso())
                continue
            if status not in (RUNNING, CANCELLING) and not (
                status == PAUSED and started
            ):
                continue

            attempt = _safe_int(job.get("attempt"), 0)
            max_retries = _safe_int(job.get("max_retries"), 0)
            if (
                requeue_idempotent
                and bool(job.get("idempotent"))
                and attempt <= max_retries
            ):
                self.store.append_event(
                    job_id,
                    "state",
                    {"state": "queued", "reason": "daemon_restart_requeue"},
                )
                self._update_job(
                    job_id,
                    status=QUEUED,
                    lease=None,
                    updated_at=_utc_iso(),
                )
                requeued.append(job_id)
                self._push(
                    job_id,
                    _safe_int(job.get("priority"), 0),
                    str(job.get("created_at") or _utc_iso()),
                )
                continue

            finished_at = _utc_iso()
            summary = {
                "ok": False,
                "returncode": 5,
                "phase": "interrupted",
                "status": INTERRUPTED,
                "error": "daemon restarted while the job was running",
                "code": "JOB_INTERRUPTED",
                "reason": "daemon_restart",
                "attempt": attempt,
                "finished_at": finished_at,
            }
            self.store.write_result(job_id, summary)
            self._finalize_job(
                job_id,
                {
                    "status": INTERRUPTED,
                    "finished_at": finished_at,
                    "lease": None,
                    "result": summary,
                    "error": summary["error"],
                    "error_code": "JOB_INTERRUPTED",
                    "updated_at": finished_at,
                },
                [
                    ("state", {"state": INTERRUPTED, "reason": "daemon_restart"}),
                    (
                        "done",
                        {
                            "ok": False,
                            "status": INTERRUPTED,
                            "reason": "daemon_restart",
                        },
                    ),
                ],
            )
            interrupted.append(job_id)

        self._recovery = {
            "queued": queued,
            "interrupted": interrupted,
            "requeued": requeued,
            "paused": paused,
        }
        return dict(self._recovery)

    @property
    def recovery(self) -> dict[str, Any]:
        return dict(self._recovery)
