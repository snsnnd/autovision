"""Thread-safe in-process event bus backing the daemon SSE progress stream.

Each daemon RPC request (identified by a filename-safe ``request_id``) owns a
small ring buffer of recent events plus a set of live subscriber queues. A
subscriber first receives the buffered backlog and then live events as they are
published; multiple subscribers may attach to the same request and late
subscribers still receive the preserved backlog.

Finished requests are retained for a short TTL (default 5 minutes) after
completion so a client that reconnects just after the RPC returns can still
replay the terminal ``done`` event. A periodic/opportunistic sweep removes
expired requests, and the per-request ring buffer bounds memory even for very
chatty commands.

This module must never raise into command execution: every public mutation
swallows internal failures. Callers treat event delivery as best-effort
telemetry.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Iterator

from .errors import UsageError

# Event names used by the daemon progress stream. Unknown names are tolerated
# (forward compatibility) but these are the documented ones.
EVENT_TYPES = ("start", "progress", "log", "metric", "state", "result", "error", "done")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CLOSED = object()


def validate_request_id(raw: str | None) -> str:
    """Validate a client-supplied request id (uuid-like / filename-safe).

    Accepted shape: 1-64 characters from ``[A-Za-z0-9_-]``. Rejects path
    separators, dots, NUL bytes and empty values so the id is safe to reuse in
    URLs and (if ever needed) file names.
    """
    text = str(raw or "").strip()
    if not text:
        raise UsageError("request_id 不能为空")
    if not _REQUEST_ID_RE.match(text):
        raise UsageError(
            f"非法 request_id: {raw!r}（只允许 1-64 位字母/数字/下划线/连字符）"
        )
    return text


def _utc_iso(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return moment.isoformat(timespec="milliseconds")


class _RequestState:
    __slots__ = ("events", "subscribers", "next_seq", "finished", "finished_at", "status", "last_activity")

    def __init__(self, buffer_size: int, now: float) -> None:
        self.events: Deque[dict[str, Any]] = deque(maxlen=buffer_size)
        self.subscribers: set[queue.Queue[Any]] = set()
        self.next_seq = 1
        self.finished = False
        self.finished_at: float | None = None
        self.status: str | None = None
        self.last_activity = now


class EventBus:
    """Per-request ring buffers + live subscriber fan-out with TTL cleanup."""

    def __init__(
        self,
        *,
        buffer_size: int = 512,
        ttl_s: float = 300.0,
        queue_size: int = 1024,
        clock: Any = time.monotonic,
    ) -> None:
        self.buffer_size = max(1, int(buffer_size))
        self.ttl_s = max(0.0, float(ttl_s))
        self.queue_size = max(1, int(queue_size))
        self._clock = clock
        self._lock = threading.Lock()
        self._requests: dict[str, _RequestState] = {}

    # ---- internals ------------------------------------------------------
    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:  # pragma: no cover - defensive
            return time.monotonic()

    def _get_or_create_locked(self, request_id: str) -> _RequestState:
        state = self._requests.get(request_id)
        if state is None:
            state = _RequestState(self.buffer_size, self._now())
            self._requests[request_id] = state
        return state

    def _sweep_locked(self, now: float) -> int:
        stale: list[str] = []
        for rid, state in self._requests.items():
            if state.finished_at is not None:
                if now - state.finished_at >= self.ttl_s:
                    stale.append(rid)
            elif not state.subscribers and now - state.last_activity >= self.ttl_s:
                # Never finished (crashed command / abandoned request).
                stale.append(rid)
        for rid in stale:
            self._requests.pop(rid, None)
        return len(stale)

    def _close_subscribers_locked(self, state: _RequestState) -> None:
        for sub in list(state.subscribers):
            try:
                sub.put_nowait(_CLOSED)
            except queue.Full:
                # Drop one buffered item to make room for the close marker.
                try:
                    sub.get_nowait()
                    sub.put_nowait(_CLOSED)
                except (queue.Empty, queue.Full):
                    pass

    # ---- public API -----------------------------------------------------
    def publish(self, request_id: str, event: str, data: Any = None, *, ts: float | None = None) -> dict[str, Any] | None:
        """Append one event and fan it out to live subscribers.

        Returns the event dict on success, ``None`` if the bus failed. Never
        raises into command execution.
        """
        rid = str(request_id or "")
        if not rid:
            return None
        try:
            kind = str(event or "log")
            payload = data if data is not None else {}
            now = self._now()
            with self._lock:
                self._sweep_locked(now)
                state = self._get_or_create_locked(rid)
                item = {
                    "request_id": rid,
                    "seq": state.next_seq,
                    "event": kind,
                    "data": payload,
                    "ts": _utc_iso(ts),
                }
                state.next_seq += 1
                state.last_activity = now
                state.events.append(item)
                for sub in list(state.subscribers):
                    try:
                        sub.put_nowait(item)
                    except queue.Full:
                        # Slow client: drop this event for it only. The ring
                        # buffer still holds the backlog for reconnects.
                        pass
                return item
        except Exception:  # pragma: no cover - defensive, telemetry only
            return None

    def finish(self, request_id: str, status: str = "ok") -> bool:
        """Mark a request complete and keep its backlog until the TTL expires."""
        rid = str(request_id or "")
        if not rid:
            return False
        try:
            now = self._now()
            with self._lock:
                self._sweep_locked(now)
                state = self._requests.get(rid)
                if state is None:
                    return False
                state.finished = True
                state.finished_at = now
                state.status = str(status or "ok")
                state.last_activity = now
                self._close_subscribers_locked(state)
                return True
        except Exception:  # pragma: no cover - defensive
            return False

    def subscribe(
        self,
        request_id: str,
        *,
        timeout: float = 0.5,
        stop_event: threading.Event | None = None,
        after_seq: int = 0,
    ) -> Iterator[dict[str, Any] | None]:
        """Yield backlog then live events for ``request_id``.

        ``None`` is yielded on each quiet poll interval so a streaming caller
        can emit heartbeats / check its own stop flag. The iterator terminates
        when the request is finished (a close marker is emitted by
        :meth:`finish`) or ``stop_event`` is set. The caller should close the
        generator to detach the subscriber promptly.

        ``after_seq`` replays only buffered events whose ``seq`` is strictly
        greater than it. A client that detected a gap in the live stream can
        reconnect with its last seen ``seq`` and receive the missing tail
        without re-reading older events.
        """
        rid = str(request_id or "")
        poll = max(0.01, float(timeout))
        floor = int(after_seq or 0)
        sub: queue.Queue[Any] = queue.Queue(maxsize=self.queue_size)
        state: _RequestState | None = None
        try:
            with self._lock:
                state = self._get_or_create_locked(rid)
                backlog = [item for item in state.events if int(item["seq"]) > floor]
                finished = state.finished
                state.subscribers.add(sub)
            for item in backlog:
                yield item
            if finished:
                return
            while True:
                if stop_event is not None and stop_event.is_set():
                    return
                try:
                    item = sub.get(timeout=poll)
                except queue.Empty:
                    yield None
                    continue
                if item is _CLOSED:
                    return
                yield item
        finally:
            if state is not None:
                with self._lock:
                    state.subscribers.discard(sub)

    def sweep(self, now: float | None = None) -> int:
        """Remove expired requests; returns the number of requests removed."""
        try:
            moment = self._now() if now is None else float(now)
            with self._lock:
                return self._sweep_locked(moment)
        except Exception:  # pragma: no cover - defensive
            return 0

    def has_request(self, request_id: str) -> bool:
        with self._lock:
            return str(request_id or "") in self._requests

    def backlog(self, request_id: str) -> list[dict[str, Any]]:
        """Return a copy of the retained events for a request."""
        with self._lock:
            state = self._requests.get(str(request_id or ""))
            return list(state.events) if state is not None else []

    def backlog_after(self, request_id: str, seq: int) -> list[dict[str, Any]]:
        """Return retained events whose ``seq`` is strictly greater than ``seq``.

        This is the resync primitive behind ``GET /v1/events?after_seq=``. An
        empty list means the client is already caught up (or the request is
        unknown/expired); callers should check :meth:`has_request` first when
        they need to distinguish the two cases.
        """
        try:
            floor = int(seq or 0)
        except (TypeError, ValueError):
            floor = 0
        with self._lock:
            state = self._requests.get(str(request_id or ""))
            if state is None:
                return []
            return [item for item in state.events if int(item["seq"]) > floor]

    def active_requests(self) -> list[dict[str, Any]]:
        """Return snapshots of requests that have not finished yet.

        Used by ``/v1/status`` so a control client can discover the current
        request ids and subscriber counts before issuing pause/resume/cancel.
        """
        with self._lock:
            return [
                {
                    "request_id": rid,
                    "status": state.status,
                    "subscribers": len(state.subscribers),
                    "buffered": len(state.events),
                    "last_seq": state.next_seq - 1,
                }
                for rid, state in self._requests.items()
                if not state.finished
            ]

    def recent_requests(self) -> list[dict[str, Any]]:
        """Return snapshots of finished requests still retained within the TTL.

        ``active_requests`` only lists in-flight work; a client that wants to
        attach to a run that just completed (for example Tune Lab) needs the
        finished-but-not-yet-swept requests as well. Expired entries are
        swept first so callers never observe a request past its TTL.
        """
        try:
            now = self._now()
            with self._lock:
                self._sweep_locked(now)
                return [
                    {
                        "request_id": rid,
                        "status": state.status,
                        "finished": True,
                        "finished_at": _utc_iso(state.finished_at),
                        "seq": state.next_seq - 1,
                        "buffered": len(state.events),
                    }
                    for rid, state in self._requests.items()
                    if state.finished
                ]
        except Exception:  # pragma: no cover - defensive, discovery only
            return []

    def last_seq(self, request_id: str) -> int:
        with self._lock:
            state = self._requests.get(str(request_id or ""))
            return (state.next_seq - 1) if state is not None else 0

    def status(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._requests.get(str(request_id or ""))
            if state is None:
                return None
            return {
                "request_id": str(request_id),
                "finished": state.finished,
                "status": state.status,
                "subscribers": len(state.subscribers),
                "buffered": len(state.events),
                "last_seq": state.next_seq - 1,
            }

    def request_count(self) -> int:
        with self._lock:
            return len(self._requests)
