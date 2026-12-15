"""Bounded, session-isolated queue for native MVP callback events.

The C++ callback must copy SDK-owned memory before handing an event to this
module.  This queue deliberately performs no disk I/O and never calls back
into the native kernel.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .errors import UsageError


@dataclass(frozen=True)
class NativeEvent:
    event_id: str
    session_id: str
    major: int
    minor: int
    component: str
    received_at: str
    frame_id: str | int | None = None
    inspection_id: str | None = None
    payload: bytes | None = None
    dropped_before: int = 0
    sync_status: str = "event_received"

    def to_dict(self, *, include_payload: bool = False) -> dict[str, Any]:
        data = asdict(self)
        if not include_payload:
            data.pop("payload", None)
        elif self.payload is not None:
            data["payload_size"] = len(self.payload)
        return data


class NativeEventQueue:
    """Thread-safe bounded queue owned by exactly one native session."""

    def __init__(self, session_id: str, *, maxsize: int = 1024) -> None:
        session = str(session_id or "").strip()
        if not session:
            raise UsageError("native event queue 需要非空 session_id")
        if maxsize <= 0:
            raise UsageError("native event queue maxsize 必须大于 0")
        self.session_id = session
        self.maxsize = int(maxsize)
        self._queue: queue.Queue[NativeEvent] = queue.Queue(maxsize=self.maxsize)
        self._lock = threading.Lock()
        self._closed = False
        self._accepted = 0
        self._dropped = 0

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def publish(
        self,
        *,
        major: int,
        minor: int = 0,
        component: str = "",
        frame_id: str | int | None = None,
        inspection_id: str | None = None,
        payload: bytes | bytearray | memoryview | None = None,
        received_at: str | None = None,
    ) -> bool:
        """Copy and enqueue one callback event without blocking.

        Returns ``False`` after close or when the queue is full.  Full queues
        increment a visible drop counter; they never silently discard an
        already accepted event.
        """
        owned_payload = bytes(payload) if payload is not None else None
        with self._lock:
            if self._closed:
                return False
            dropped_before = self._dropped
            event = NativeEvent(
                event_id=f"evt-{uuid.uuid4().hex}",
                session_id=self.session_id,
                major=int(major),
                minor=int(minor),
                component=str(component or ""),
                frame_id=frame_id,
                inspection_id=str(inspection_id) if inspection_id not in (None, "") else None,
                received_at=received_at or datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                payload=owned_payload,
                dropped_before=dropped_before,
                sync_status="exact" if inspection_id not in (None, "") and frame_id is not None else "event_received",
            )
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                self._dropped += 1
                return False
            self._accepted += 1
            return True

    def get(self, timeout: float | None = None) -> NativeEvent | None:
        if timeout is not None and timeout < 0:
            raise UsageError("event queue timeout 不能为负数")
        try:
            return self._queue.get(timeout=timeout) if timeout is not None else self._queue.get_nowait()
        except queue.Empty:
            return None

    def drain(self, *, limit: int | None = None) -> list[NativeEvent]:
        if limit is not None and limit < 0:
            raise UsageError("event queue drain limit 不能为负数")
        events: list[NativeEvent] = []
        while limit is None or len(events) < limit:
            event = self.get()
            if event is None:
                break
            events.append(event)
        return events

    def close(self, *, drain: bool = False) -> list[NativeEvent]:
        with self._lock:
            self._closed = True
        return self.drain() if drain else []

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "session_id": self.session_id,
                "maxsize": self.maxsize,
                "queued": self._queue.qsize(),
                "accepted": self._accepted,
                "dropped": self._dropped,
                "closed": self._closed,
            }
