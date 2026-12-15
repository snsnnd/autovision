"""Thread-local progress channel shared by local and daemon CLI execution.

Progress callbacks never print directly: they call :func:`emit`. When a writer
is registered on the current thread (the daemon does this per RPC request), the
line is routed there; otherwise it falls back to ``sys.stderr`` so local mode
keeps its historical behavior.

The daemon registers a :class:`ProgressFileWriter` for the duration of one
``/v1/rpc`` request. Each request owns its own file and thread-local writer, so
concurrent requests never share a stream.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

from .errors import UsageError

ProgressWriter = Callable[[str], None]

_local = threading.local()


def set_writer(writer: ProgressWriter | None) -> None:
    """Register (or replace) the progress writer for the current thread."""
    _local.writer = writer


def clear_writer() -> None:
    """Remove any writer registered on the current thread."""
    _local.writer = None


def get_writer() -> ProgressWriter | None:
    return getattr(_local, "writer", None)


def set_event_context(request_id: str | None, event_bus: Any | None) -> None:
    """Attach an event bus + request id to the current thread.

    The daemon sets this for the duration of one RPC request so every
    :func:`emit` call is additionally published as a ``progress`` event.
    Local mode never sets it, so behavior is unchanged.
    """
    _local.event_request_id = request_id
    _local.event_bus = event_bus


def clear_event_context() -> None:
    """Detach any event bus context from the current thread."""
    _local.event_request_id = None
    _local.event_bus = None


def get_event_context() -> tuple[str | None, Any | None]:
    return (
        getattr(_local, "event_request_id", None),
        getattr(_local, "event_bus", None),
    )


def set_job_context(job_id: str | None, job_store: Any | None) -> None:
    """Attach a durable job store + job id to the current thread.

    The daemon sets this for a persistent job execution so every
    :func:`emit` line is mirrored into ``events.jsonl`` (and the optional
    ``progress.jsonl``) in addition to the in-memory event bus.
    """
    _local.job_id = job_id
    _local.job_store = job_store


def clear_job_context() -> None:
    _local.job_id = None
    _local.job_store = None


def get_job_context() -> tuple[str | None, Any | None]:
    return (
        getattr(_local, "job_id", None),
        getattr(_local, "job_store", None),
    )


def _publish_event(line: str) -> None:
    """Best-effort publish of one progress line to the thread-local sinks."""
    request_id, event_bus = get_event_context()
    if request_id and event_bus is not None:
        try:
            event_bus.publish(request_id, "progress", {"line": line})
        except Exception:
            # Telemetry must never break command execution.
            pass
    job_id, job_store = get_job_context()
    if job_id and job_store is not None:
        try:
            job_store.append_event(job_id, "progress", {"line": line})
        except Exception:
            pass
        try:
            job_store.append_progress(job_id, line)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Per-request control plane (pause / resume / cancel)
# ---------------------------------------------------------------------------

_CONTROL_TERMINAL = ("cancelled", "finished")


class RequestControl:
    """Thread-safe pause/resume/cancel state for one daemon RPC request.

    Semantics:

    * ``resume_event`` is **set while running** and cleared while paused, so a
      command handler can block cheaply on ``resume_event.wait()``.
    * ``cancel_event`` is set once cancellation is requested; it is terminal.
      Cancelling also sets ``resume_event`` so a paused handler wakes promptly.
    * State transitions are published to the event bus as ``state`` events
      (``running`` / ``paused`` / ``resumed`` / ``cancelling`` / ``cancelled``),
      best effort; telemetry never raises into command execution.

    Cancellation is cooperative: it takes effect at the next boundary the
    handler checks. It never interrupts a parameter write or an in-flight
    sample mid-operation.
    """

    def __init__(self, request_id: str, *, event_bus: Any | None = None) -> None:
        self.request_id = str(request_id)
        self._event_bus = event_bus
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._state = "running"

    # ---- read-only views -------------------------------------------------
    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel

    @property
    def resume_event(self) -> threading.Event:
        return self._resume

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def is_paused(self) -> bool:
        return not self._resume.is_set() and not self._cancel.is_set()

    # ---- transitions -----------------------------------------------------
    def _publish_state(self, state: str) -> None:
        if self._event_bus is None:
            return
        try:
            self._event_bus.publish(self.request_id, "state", {"state": state})
        except Exception:  # pragma: no cover - telemetry only
            pass

    def mark_running(self) -> None:
        """Publish the initial ``running`` state (called on registration)."""
        self._publish_state("running")

    def apply(self, action: str) -> dict[str, Any]:
        """Apply one control action; returns a JSON-friendly receipt.

        Never raises for an invalid action (callers validate first). A request
        already in a terminal state reports ``terminal=True`` and changes
        nothing, letting the HTTP layer answer ``409``.
        """
        publish: str | None = None
        with self._lock:
            if self._state in _CONTROL_TERMINAL:
                return {"changed": False, "terminal": True, "state": self._state, "action": action}
            if action == "pause":
                if self._state == "paused":
                    return {"changed": False, "terminal": False, "state": self._state, "action": action}
                if self._state == "cancelling":
                    return {"changed": False, "terminal": False, "state": self._state, "action": action}
                self._state = "paused"
                self._resume.clear()
                publish = "paused"
            elif action == "resume":
                if self._state != "paused":
                    return {"changed": False, "terminal": False, "state": self._state, "action": action}
                self._state = "running"
                self._resume.set()
                publish = "resumed"
            elif action == "cancel":
                if self._state == "cancelling":
                    return {"changed": False, "terminal": False, "state": self._state, "action": action}
                self._state = "cancelling"
                self._cancel.set()
                self._resume.set()
                publish = "cancelling"
            else:
                return {"changed": False, "terminal": False, "state": self._state, "action": action, "error": "invalid action"}
        if publish is not None:
            self._publish_state(publish)
        return {"changed": True, "terminal": False, "state": self._state, "action": action}

    def finish(self) -> dict[str, Any]:
        """Mark the request terminal; publishes ``cancelled`` if cancelled."""
        with self._lock:
            if self._state in _CONTROL_TERMINAL:
                return {"state": self._state, "cancelled": self._state == "cancelled"}
            cancelled = self._cancel.is_set()
            self._state = "cancelled" if cancelled else "finished"
            self._resume.set()
        if cancelled:
            self._publish_state("cancelled")
        return {"state": self._state, "cancelled": cancelled}

    # ---- cooperative checkpoints ----------------------------------------
    def pause_point(self, *, progress: ProgressWriter | None = None, where: str = "") -> bool:
        """Block while paused; return True when cancellation is requested.

        Call this only at safe boundaries (between candidates/stages), never
        inside a parameter write or sample loop.
        """
        if self._cancel.is_set():
            return True
        if self._resume.is_set():
            return False
        if progress is not None:
            suffix = f" at {where}" if where else ""
            try:
                progress(f"paused{suffix}; waiting for resume/cancel")
            except Exception:  # noqa: BLE001 - progress is diagnostic only
                pass
        while not self._resume.wait(0.1):
            if self._cancel.is_set():
                return True
        return self._cancel.is_set()

    # Backwards-friendly alias for handlers that model a stop check.
    def checkpoint(self, *, progress: ProgressWriter | None = None, where: str = "") -> bool:
        return self.pause_point(progress=progress, where=where)


def set_control_context(control: RequestControl | None) -> None:
    """Attach the current request's control state to the current thread."""
    _local.control = control


def clear_control_context() -> None:
    _local.control = None


def get_control_context() -> RequestControl | None:
    return getattr(_local, "control", None)


def control_state() -> str | None:
    """Return the current thread's control state (``None`` when not routed)."""
    control = get_control_context()
    return control.state if control is not None else None


@contextlib.contextmanager
def suspend_control() -> Iterator[None]:
    """Temporarily detach control (cleanup/finally must run to completion).

    ``checkpoint()`` becomes a no-op inside this context. The previous control
    is restored on exit even when the body raises.
    """
    previous = get_control_context()
    set_control_context(None)
    try:
        yield
    finally:
        set_control_context(previous)


def checkpoint(*, where: str = "", progress: ProgressWriter | None = None) -> bool:
    """Stable cooperative checkpoint helper for long-running commands.

    Returns ``True`` when cancellation was requested (callers should stop and
    unwind through their existing ``finally`` cleanup), ``False`` otherwise.
    Blocks while the request/job is paused. Safe to call when no daemon control
    context is registered (local CLI): it is a no-op returning ``False``.
    """
    control = get_control_context()
    if control is None:
        return False
    try:
        return bool(control.pause_point(progress=progress, where=where))
    except Exception:  # pragma: no cover - diagnostic control is best effort
        try:
            return bool(control.is_cancelled())
        except Exception:
            return False


def emit(line: str) -> None:
    """Deliver one progress line to the registered writer, else ``stderr``.

    When a thread-local event context is registered, the line is also
    published to the daemon event bus (SSE) before the file/stderr fallback.

    Delivery failures are swallowed: progress is diagnostic and must never
    change a command's outcome or return code.
    """
    text = f"{line}"
    _publish_event(text)
    writer = getattr(_local, "writer", None)
    if writer is not None:
        try:
            writer(text)
            return
        except Exception:
            # A broken daemon writer falls back to stderr rather than raising.
            pass
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:
        pass


def progress_dir(state_dir: str | Path) -> Path:
    """Return the per-request progress directory ``<state_dir>/daemon/progress``."""
    return (Path(state_dir) / "daemon" / "progress").resolve()


def sweep_progress_files(
    state_dir: str | Path,
    *,
    ttl_s: float = 300.0,
    now: float | None = None,
    keep: set[str] | None = None,
) -> int:
    """Delete progress files older than ``ttl_s`` under the progress directory.

    ``keep`` is a set of file stems (request ids) that must not be removed even
    when quiet beyond the TTL, typically in-flight daemon requests whose
    fallback file may legitimately have no recent output.

    Only regular files are considered (symlinks and directories are skipped);
    files still open by an in-flight writer cannot be unlinked on Windows and
    are retried on the next sweep. Returns the number of files removed.
    Failures are swallowed: maintenance must never affect command execution.
    """
    root = progress_dir(state_dir)
    if not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else float(now)) - max(0.0, float(ttl_s))
    keep_stems = {str(item) for item in (keep or set()) if str(item)}
    removed = 0
    try:
        candidates = list(root.rglob("*"))
    except OSError:  # pragma: no cover - defensive
        return 0
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stem in keep_stems:
                continue
            if path.stat().st_mtime <= cutoff:
                path.unlink()
                removed += 1
        except OSError:
            # Missing / locked / permission denied: leave it for the next sweep.
            continue
    return removed


def validate_progress_file(state_dir: str | Path, raw: str | Path | None) -> Path:
    """Resolve ``raw`` and require it to live under the progress directory.

    Rejects empty/relative paths, NUL bytes, and any path (including one with
    traversal components or a symlink target) that resolves outside the
    daemon-owned progress directory.
    """
    text = str(raw or "").strip()
    if not text:
        raise UsageError("progress_file 不能为空")
    if "\x00" in text:
        raise UsageError("progress_file 含非法字符")
    candidate = Path(text)
    if not candidate.is_absolute():
        raise UsageError("progress_file 必须是绝对路径")
    try:
        resolved = candidate.resolve()
    except OSError as exc:  # pragma: no cover - defensive on exotic paths
        raise UsageError(f"progress_file 无法解析: {exc}") from exc
    root = progress_dir(state_dir)
    # normcase keeps Windows drive-letter / case differences from producing a
    # false rejection while still rejecting the root dir itself.
    root_prefix = os.path.normcase(str(root)) + os.sep
    if not os.path.normcase(str(resolved)).startswith(root_prefix):
        raise UsageError("progress_file 必须位于 <state_dir>/daemon/progress/ 下")
    return resolved


class ProgressFileWriter:
    """Append progress lines to one request-scoped file.

    The file is opened once in append/line-buffered text mode; write failures
    are swallowed so a full disk or removed file never breaks the command.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._stream: TextIO | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = self.path.open("a", encoding="utf-8", buffering=1)
        except OSError:
            self._stream = None

    def __call__(self, line: str) -> None:
        stream = self._stream
        if stream is None:
            return
        try:
            with self._lock:
                stream.write(f"{line}\n")
                stream.flush()
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass

    def __enter__(self) -> "ProgressFileWriter":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def open_file_writer(path: str | Path) -> ProgressFileWriter:
    """Create a writer for ``path`` (parent directories are created lazily)."""
    return ProgressFileWriter(path)
