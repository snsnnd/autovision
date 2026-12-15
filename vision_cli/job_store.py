"""Durable on-disk store for daemon jobs and their event streams.

Layout (MVP)::

    <state_dir>/jobs/<job_id>/
        job.json        # atomic, mutable job record
        events.jsonl    # append-only durable events (monotonic ``seq``)
        result.json     # atomic terminal result summary
        progress.jsonl  # optional human-readable progress lines

Design rules:

* JSON records are written with a temp file + ``os.replace`` so readers never
  observe a half-written document and a crash leaves either the old or the new
  file, never a corrupted one.
* ``events.jsonl`` is append-only. Each line is one JSON object with a
  per-job monotonic ``seq`` starting at 1. A crash can at worst leave a
  partial trailing line; :meth:`JobStore.read_events` ignores unparsable
  lines and never rewrites prior events.
* Job ids are filename-safe (1-64 chars from ``[A-Za-z0-9_-]``); validation is
  shared with request ids.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import ConflictError, UsageError

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

JOB_JSON = "job.json"
EVENTS_JSONL = "events.jsonl"
RESULT_JSON = "result.json"
PROGRESS_JSONL = "progress.jsonl"


def validate_job_id(raw: str | None) -> str:
    """Validate a job id (filename-safe, same alphabet as request ids)."""
    text = str(raw or "").strip()
    if not text:
        raise UsageError("job_id 不能为空")
    if not _JOB_ID_RE.match(text):
        raise UsageError(
            f"非法 job_id: {raw!r}（只允许 1-64 位字母/数字/下划线/连字符）"
        )
    return text


def _utc_iso(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return moment.isoformat(timespec="milliseconds")


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Write ``data`` as JSON atomically (temp + ``os.replace``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(dict(data), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class JobStore:
    """Thread-safe, crash-tolerant persistence for one ``<state_dir>/jobs`` root."""

    def __init__(self, state_dir: str | Path) -> None:
        self.root = (Path(state_dir) / "jobs").resolve()
        self._lock = threading.RLock()
        self._next_seq: dict[str, int] = {}
        # job_id -> (mtime_ns, size, record). Polling clients read the same
        # record many times per second; a stat hit avoids re-reading the file.
        self._job_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}
        # Optional observer used by ``JobManager`` to drop in-memory snapshots
        # when retention removes their job directories. Called outside locks.
        self.on_removed: Any | None = None

    # ---- paths -----------------------------------------------------------
    def job_dir(self, job_id: str) -> Path:
        return self.root / validate_job_id(job_id)

    def job_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / JOB_JSON

    def events_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / EVENTS_JSONL

    def result_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / RESULT_JSON

    def progress_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / PROGRESS_JSONL

    # ---- job records -----------------------------------------------------
    def create(self, job: Mapping[str, Any]) -> dict[str, Any]:
        """Persist a new job record; refuses to overwrite an existing job."""
        data = dict(job)
        job_id = validate_job_id(data.get("job_id"))
        data["job_id"] = job_id
        with self._lock:
            path = self.job_path(job_id)
            if path.exists():
                raise ConflictError(f"job 已存在: {job_id}")
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(path, data)
            self._next_seq.setdefault(job_id, self._scan_last_seq_locked(job_id))
            self._job_cache.pop(job_id, None)
        return data

    def get(self, job_id: str) -> dict[str, Any] | None:
        try:
            jid = validate_job_id(job_id)
        except UsageError:
            return None
        # Reads are lock-free: writers use temp file + os.replace, so a reader
        # observes either the previous or the new complete document. Polling
        # clients must not queue behind (or starve) writer transactions.
        path = self.job_path(jid)
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (int(stat.st_mtime_ns), int(stat.st_size))
        cached = self._job_cache.get(jid)
        if cached is not None and (cached[0], cached[1]) == key:
            return dict(cached[2])
        data = _read_json(path)
        if data is not None:
            self._job_cache[jid] = (key[0], key[1], data)
        return data

    def update(self, job_id: str, **fields: Any) -> dict[str, Any]:
        """Atomically merge ``fields`` into an existing job record."""
        jid = validate_job_id(job_id)
        with self._lock:
            current = _read_json(self.job_path(jid))
            if current is None:
                raise UsageError(f"未找到 job: {jid}")
            current.update(fields)
            current["job_id"] = jid
            current.setdefault("updated_at", _utc_iso())
            _atomic_write_json(self.job_path(jid), current)
            self._job_cache.pop(jid, None)
        return current

    def list_jobs(self) -> list[dict[str, Any]]:
        """Read every valid ``job.json`` under the root (unknown files skipped)."""
        with self._lock:
            if not self.root.is_dir():
                return []
            jobs: list[dict[str, Any]] = []
            try:
                entries = list(self.root.iterdir())
            except OSError:
                return []
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                data = _read_json(entry / JOB_JSON)
                if data is not None:
                    jobs.append(data)
            return jobs

    # ---- events ----------------------------------------------------------
    def _scan_last_seq_locked(self, job_id: str) -> int:
        """Return the highest valid ``seq`` in ``events.jsonl`` (0 when absent)."""
        path = self.events_path(job_id)
        last = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        # Crash may leave a partial trailing line; ignore it.
                        continue
                    if isinstance(item, dict):
                        try:
                            last = max(last, int(item.get("seq") or 0))
                        except (TypeError, ValueError):
                            continue
        except OSError:
            return 0
        return last

    def last_seq(self, job_id: str) -> int:
        jid = validate_job_id(job_id)
        # Hot path: cached values are immutable once known (seq only grows, and
        # append_event updates the cache). Reading the dict without the lock
        # keeps status polling from contending with the worker's writes.
        cached = self._next_seq.get(jid)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._next_seq.get(jid)
            if cached is not None:
                return cached
            value = self._scan_last_seq_locked(jid)
            self._next_seq[jid] = value
            return value

    def append_event(
        self,
        job_id: str,
        event: str,
        data: Any = None,
        *,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Append one durable event and return the stored item.

        ``seq`` is assigned under the store lock, so concurrent callers (worker,
        HTTP control thread, progress callbacks) cannot interleave or duplicate
        sequence numbers.
        """
        jid = validate_job_id(job_id)
        kind = str(event or "log")
        payload = data if data is not None else {}
        with self._lock:
            last = self._next_seq.get(jid)
            if last is None:
                last = self._scan_last_seq_locked(jid)
            seq = int(last) + 1
            item = {
                "job_id": jid,
                "seq": seq,
                "event": kind,
                "data": payload,
                "ts": _utc_iso(ts),
            }
            path = self.events_path(jid)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a+b") as stream:
                # A crash may have left a partial trailing line; start our
                # append on a fresh line so it stays parseable (the partial
                # line is simply ignored by readers).
                try:
                    if stream.tell() > 0:
                        stream.seek(-1, os.SEEK_END)
                        if stream.read(1) != b"\n":
                            stream.write(b"\n")
                        stream.seek(0, os.SEEK_END)
                except OSError:
                    pass
                stream.write(
                    (json.dumps(item, ensure_ascii=False, default=str) + "\n").encode("utf-8")
                )
                stream.flush()
                os.fsync(stream.fileno())
            self._next_seq[jid] = seq
            return item

    def read_events(self, job_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        """Return parseable events whose ``seq`` is strictly greater than ``after_seq``."""
        jid = validate_job_id(job_id)
        try:
            floor = int(after_seq or 0)
        except (TypeError, ValueError):
            floor = 0
        events: list[dict[str, Any]] = []
        with self._lock:
            path = self.events_path(jid)
            try:
                with path.open("r", encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(item, dict):
                            continue
                        try:
                            seq = int(item.get("seq") or 0)
                        except (TypeError, ValueError):
                            continue
                        if seq > floor:
                            events.append(item)
            except OSError:
                return []
        return events

    def last_event(self, job_id: str) -> dict[str, Any] | None:
        """Return the last parseable durable event (``None`` when empty)."""
        jid = validate_job_id(job_id)
        with self._lock:
            path = self.events_path(jid)
            last: dict[str, Any] | None = None
            try:
                with path.open("r", encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(item, dict):
                            last = item
            except OSError:
                return None
            return last

    def finalize(
        self,
        job_id: str,
        fields: Mapping[str, Any],
        events: Iterable[tuple[str, Any]],
    ) -> dict[str, Any]:
        """Atomically persist a terminal status and its terminal events.

        Holding the store lock across the job.json write and the event appends
        prevents an SSE tail from observing a terminal status before ``done``
        exists (which would otherwise trigger a duplicate repair ``done``).
        """
        jid = validate_job_id(job_id)
        with self._lock:
            updated = self.update(jid, **dict(fields))
            for event, data in events:
                self.append_event(jid, event, data)
            return updated

    def ensure_done_event(
        self, job_id: str, data: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Ensure a terminal ``done`` event exists (atomic within the store lock).

        Recovery and the SSE tail both use this to repair the narrow crash
        window between persisting a terminal job status and appending ``done``.
        """
        jid = validate_job_id(job_id)
        with self._lock:
            last = self.last_event(jid)
            if last is not None and str(last.get("event")) == "done":
                return last
            return self.append_event(jid, "done", dict(data or {}))

    # ---- progress / result ----------------------------------------------
    def append_progress(self, job_id: str, line: str) -> None:
        """Append one raw human-readable progress line (best effort)."""
        jid = validate_job_id(job_id)
        with self._lock:
            path = self.progress_path(jid)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(f"{line}\n")
                stream.flush()

    def write_result(self, job_id: str, result: Mapping[str, Any]) -> Path:
        jid = validate_job_id(job_id)
        path = self.result_path(jid)
        _atomic_write_json(path, result)
        return path

    def read_result(self, job_id: str) -> dict[str, Any] | None:
        try:
            jid = validate_job_id(job_id)
        except UsageError:
            return None
        return _read_json(self.result_path(jid))

    # ---- retention -------------------------------------------------------
    def sweep(
        self,
        *,
        retain: int = 100,
        ttl_s: float | None = None,
        now: float | None = None,
        terminal_only: bool = True,
        terminal_statuses: Iterable[str] = (
            "succeeded",
            "failed",
            "cancelled",
            "interrupted",
        ),
    ) -> int:
        """Delete old terminal job directories (default: keep last 100).

        Never removes non-terminal jobs. Returns the number of directories
        removed. Filesystem failures are ignored so maintenance stays
        best-effort.
        """
        keep = max(0, int(retain))
        moment = time.time() if now is None else float(now)
        terminal = {str(item) for item in terminal_statuses}
        try:
            entries = [p for p in self.root.iterdir() if p.is_dir()]
        except OSError:
            return 0

        candidates: list[tuple[float, Path, dict[str, Any] | None]] = []
        for entry in entries:
            data = _read_json(entry / JOB_JSON)
            if terminal_only and data is not None and str(data.get("status")) not in terminal:
                continue
            if terminal_only and data is None:
                # Unreadable job.json: leave it alone; never guess.
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, entry, data))
        candidates.sort(key=lambda row: row[0], reverse=True)

        removed = 0
        removed_ids: list[str] = []
        for index, (mtime, entry, _data) in enumerate(candidates):
            too_many = index >= keep
            too_old = ttl_s is not None and (moment - mtime) > float(ttl_s)
            if not too_many and not too_old:
                continue
            try:
                shutil.rmtree(entry)
                removed += 1
                removed_ids.append(entry.name)
                with self._lock:
                    self._next_seq.pop(entry.name, None)
                    self._job_cache.pop(entry.name, None)
            except OSError:
                continue
        observer = self.on_removed
        if observer is not None and removed_ids:
            try:
                observer(removed_ids)
            except Exception:  # pragma: no cover - observation is best effort
                pass
        return removed
