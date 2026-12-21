"""Serialized JSONL client for the Phase 3 native worker protocol.

The checked-in C++ bridge does not yet implement ``serve``. Auto-discovery
therefore requires an explicit ``serve_supported=True`` capability assertion;
an explicit command/factory is an alternative for a separately built worker.
Neither option implies that the real native kernel has been verified.

``worker_factory`` follows ``subprocess.Popen(command, **kwargs)`` and returns
binary stdin/stdout pipes plus poll/wait/terminate/kill methods. stderr is an
isolated file, never a protocol pipe. Factories must return promptly, like Popen
(process creation itself is not interruptible on all platforms).

Call open() (or use a context manager) before request(). Successful calls return
the complete response envelope. Failures raise RuntimeFailure with structured
``details``. A broken session never reconnects or replays: reset() explicitly
starts a fresh worker, losing all worker state. The caller must prepare it anew.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from . import native_client
from .config import DEFAULT_BIN_DIR, RuntimeConfig
from .errors import RuntimeFailure, UsageError


def _positive_seconds(value: float, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"{name} must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise UsageError(f"{name} must be a finite positive number")
    return number


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


class NativeSessionRegistry:
    """Daemon-side registry of warm native sessions (thread-safe, explicit close)."""

    def __init__(self, cfg: RuntimeConfig, *, session_factory: Callable[..., Any] | None = None) -> None:
        self.cfg = cfg
        self._factory = session_factory or NativeSession
        self._lock = threading.Lock()
        self._sessions: dict[str, Any] = {}

    def open(self, session_id: str, **kwargs: Any) -> dict[str, Any]:
        key = str(session_id or "").strip()
        if not key:
            raise UsageError("session_id 不能为空")
        with self._lock:
            if key in self._sessions:
                return {"session_id": key, "already_open": True, "fingerprint": self._sessions[key].fingerprint}
            kwargs.setdefault("local", True)
            kwargs.setdefault("serve_supported", True)
            session = self._factory(self.cfg, **kwargs)
            session.open()
            self._sessions[key] = session
            return {"session_id": key, "already_open": False, "fingerprint": session.fingerprint}

    def request(self, session_id: str, op: str, args: dict[str, Any] | None = None,
                *, timeout: float | None = None) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(str(session_id))
        if session is None:
            raise UsageError(f"native session 未打开: {session_id}")
        return session.request(op, timeout=timeout, **(args or {}))

    def close(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.pop(str(session_id), None)
        if session is None:
            return {"session_id": session_id, "closed": False}
        session.close()
        return {"session_id": session_id, "closed": True}

    def close_all(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.items())
            self._sessions.clear()
        out: list[dict[str, Any]] = []
        for key, session in sessions:
            try:
                session.close()
                out.append({"session_id": key, "closed": True})
            except Exception as exc:  # noqa: BLE001
                out.append({"session_id": key, "closed": False, "error": f"{type(exc).__name__}: {exc}"})
        return out

    def status(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.items())
        return [
            {
                "session_id": key,
                "fingerprint": session.fingerprint,
                "crash_counter": session.crash_counter,
                "latency": session.operation_latency,
            }
            for key, session in sessions
        ]


class NativeSession:
    """One worker and one in-flight request; no host lifecycle ownership.

    timeout is seconds; deadline is an absolute time.monotonic() value. When
    both are supplied the earlier limit wins. Cleanup has its own bounded
    close_timeout budget, so a timed-out call can take that much longer to reap
    the worker. Fingerprints identify worker generations, not kernel versions.
    """

    def __init__(
        self,
        cfg: RuntimeConfig | None = None,
        *,
        command: Sequence[str] | None = None,
        worker_factory: Callable[..., Any] | None = None,
        session_id: str | None = None,
        host: str = "127.0.0.1",
        timeout: float = 20.0,
        close_timeout: float = 1.0,
        serve_supported: bool = False,
        local: bool = False,
        max_response_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.cfg = cfg or RuntimeConfig.load()
        self.local = bool(local)
        self._cwd: str | None = None
        if command is not None and (isinstance(command, (str, bytes)) or not command):
            raise UsageError("command must be a non-empty argument sequence")
        self._command = None if command is None else [str(arg) for arg in command]
        self._factory = worker_factory or subprocess.Popen
        self._injected_factory = worker_factory is not None
        self.session_id = session_id if session_id is not None else f"session-{uuid.uuid4().hex}"
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise UsageError("session_id must be a non-empty string")
        self.timeout = _positive_seconds(timeout, "timeout")
        self.close_timeout = _positive_seconds(close_timeout, "close_timeout")
        if type(max_response_bytes) is not int or max_response_bytes <= 0:
            raise UsageError("max_response_bytes must be a positive integer")
        self.max_response_bytes = max_response_bytes
        self.host = host
        self._serve_supported = serve_supported
        # Never use a caller-provided session name as a filesystem path.
        self._directory_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._latencies: dict[str, dict[str, float | int]] = {}
        self._crash_counter = 0
        self._generation = 0
        self._fingerprint: str | None = None
        self._state = "new"
        self._worker: Any = None
        self._io_thread: threading.Thread | None = None
        self._io_tasks: queue.SimpleQueue | None = None
        self._stderr: Any = None
        self._stderr_path: Path | None = None
        self._next_id = 0
        self._open_response: dict[str, Any] | None = None

    @property
    def fingerprint(self) -> str | None:
        return self._fingerprint

    @property
    def stderr_log(self) -> Path | None:
        return self._stderr_path

    @property
    def crash_counter(self) -> int:
        return self._crash_counter

    @property
    def operation_latency(self) -> dict[str, dict[str, float | int]]:
        """Bounded per-operation aggregates, including failed calls and lock wait."""
        with self._metrics_lock:
            return {op: dict(row) for op, row in self._latencies.items()}

    def __enter__(self) -> "NativeSession":
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def _limit(self, timeout: float | None, deadline: float | None) -> float:
        limit = time.monotonic() + (self.timeout if timeout is None else _positive_seconds(timeout, "timeout"))
        if deadline is not None:
            try:
                absolute = float(deadline)
            except (TypeError, ValueError) as exc:
                raise UsageError("deadline must be a finite monotonic timestamp") from exc
            if not math.isfinite(absolute):
                raise UsageError("deadline must be a finite monotonic timestamp")
            limit = min(limit, absolute)
        return limit

    def _error(self, code: str, message: str, op: str, **details: Any) -> RuntimeFailure:
        info = {
            "code": code,
            "phase": op,
            "transport": "native_worker",
            "source": "native_worker",
            "retryable": False,
            "session": self.session_id,
            "fingerprint": self.fingerprint,
            "generation": self._generation,
            "stderr_log": str(self.stderr_log) if self.stderr_log else None,
            **details,
        }
        return RuntimeFailure(message, phase=str(info["phase"]), details=info,
                              partial=bool(info.get("outcome_unknown")))

    def _record(self, op: str, started: float, failed: bool) -> None:
        elapsed = (time.monotonic() - started) * 1000
        with self._metrics_lock:
            row = self._latencies.setdefault(op, {"count": 0, "failed_count": 0, "total_ms": 0.0,
                                                   "last_ms": 0.0, "max_ms": 0.0})
            row["count"] += 1
            row["failed_count"] += int(failed)
            row["total_ms"] += elapsed
            row["last_ms"] = elapsed
            row["max_ms"] = max(row["max_ms"], elapsed)

    def _acquire(self, limit: float, op: str) -> None:
        remaining = limit - time.monotonic()
        if remaining <= 0 or not self._lock.acquire(timeout=remaining):
            # Do not kill somebody else's in-flight request on lock timeout.
            raise self._error("BRIDGE_TIMEOUT", "Session request deadline expired waiting for lock", op,
                              stage="lock", request_sent=False, outcome_unknown=False)

    def open(self, *, timeout: float | None = None, deadline: float | None = None) -> dict[str, Any]:
        """Start a worker and exchange session-open; repeated open is idempotent."""
        limit = self._limit(timeout, deadline)
        self._acquire(limit, "session-open")
        try:
            if self._state == "open":
                self._check_alive("session-open")
                # Keep callers from mutating the cached handshake.
                return json.loads(json.dumps(self._open_response))
            if self._state != "new":
                raise self._error("BRIDGE_SESSION_CLOSED" if self._state == "closed" else "BRIDGE_SESSION_BROKEN",
                                  "Call reset() explicitly to start a fresh worker", "session-open")
            return self._start(limit)
        finally:
            self._lock.release()

    def _resolve_command(self) -> list[str]:
        if self._command is not None:
            return list(self._command)
        bridge = native_client.find_native_bridge(self.cfg)
        if bridge is None and not self._injected_factory:
            raise self._error("BRIDGE_NOT_FOUND", "Native bridge executable was not found", "session-open")
        if bridge is not None and not self._injected_factory:
            compatibility = native_client.native_bridge_compatibility(self.cfg, bridge)
            if compatibility.get("compatible") is False:
                details = {**compatibility, "reason": "bridge_incompatible"}
                raise self._error("BRIDGE_START_FAILED", "原生桥接器与当前 MVP 内核版本不兼容",
                                  "session-open", **details)
        if not self._serve_supported and not self._injected_factory:
            raise self._error("BRIDGE_SERVE_UNSUPPORTED",
                              "The bundled C++ bridge has no serve protocol. Supply a compatible worker "
                              "command, or explicitly assert serve_supported for a verified build.",
                              "session-open", capabilities={"serve": False}, bridge=str(bridge))
        if self.local:
            if bridge is None:
                raise self._error("BRIDGE_NOT_FOUND", "本地 serve 需要 mvp_bridge.exe", "session-open")
            exe = native_client._ensure_local_sandbox(self.cfg, bridge)
            self._cwd = str(exe.parent)
            return [str(exe), "serve", "--local"]
        return [str(bridge) if bridge else "mvp_bridge.exe", "serve", "--connect", self.host]

    def _start(self, limit: float) -> dict[str, Any]:
        command = self._resolve_command()
        root = (self.cfg.state_dir / "native_runtime" / "sessions" / self._directory_id).resolve()
        # Also reject symlinks/junctions redirecting an apparent state directory
        # into the protected installation, even when a custom bin_dir is used.
        for protected in (self.cfg.bin_dir.resolve(), DEFAULT_BIN_DIR.resolve()):
            if root == protected or protected in root.parents:
                raise UsageError("Native worker state must be isolated from bin_dir")
        self._generation += 1
        directory = root / str(self._generation)
        self._fingerprint = hashlib.sha256(json.dumps({
            "session": self.session_id, "generation": self._generation,
            "command": command, "directory": str(directory), "bin_dir": str(self.cfg.bin_dir),
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        try:
            directory.mkdir(parents=True, exist_ok=False)
            self._stderr_path = directory / "stderr.log"
            self._stderr = self._stderr_path.open("wb")
            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._worker = self._factory(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=self._stderr, cwd=self._cwd or str(directory),
                                         env=native_client._bridge_env(self.cfg), shell=False,
                                         **popen_kwargs)
            if self._worker.stdin is None or self._worker.stdout is None:
                raise OSError("worker_factory must provide binary stdin/stdout pipes")
        except (OSError, ValueError) as exc:
            self._state = "broken"
            self._dispose(abort=True)
            raise self._error("BRIDGE_START_FAILED", str(exc), "session-open") from exc
        try:
            response = self._exchange("session-open", {}, limit)
        except BaseException:
            self._state = "broken"
            self._dispose(abort=True)
            raise
        self._state = "open"
        self._open_response = response
        return json.loads(json.dumps(response))

    def _check_alive(self, op: str) -> None:
        returncode = self._worker.poll()
        if returncode is not None:
            self._crash_counter += 1
            self._state = "broken"
            self._dispose(abort=True)
            raise self._error("BRIDGE_CRASHED", "Native worker exited unexpectedly", op,
                              returncode=returncode, request_sent=False, outcome_unknown=False)

    def request(self, op: str, *, timeout: float | None = None,
                deadline: float | None = None, **args: Any) -> dict[str, Any]:
        """Send exactly once. timeout/deadline are client controls, not wire args."""
        if not isinstance(op, str) or not op.strip():
            raise UsageError("op must be a non-empty string")
        if op in {"session-open", "session-close", "session-reset"}:
            raise UsageError("Use open(), close() or reset() for session lifecycle operations")
        limit = self._limit(timeout, deadline)
        started = time.monotonic()
        failed = True
        acquired = False
        try:
            self._acquire(limit, op)
            acquired = True
            if self._state != "open":
                raise self._error(f"bridge_session_{'not_open' if self._state == 'new' else self._state}",
                                  "Session is not open; no request was sent", op, request_sent=False)
            result = self._exchange(op, args, limit)
            failed = False
            return result
        finally:
            if acquired:
                self._lock.release()
            self._record(op, started, failed)

    def _exchange(self, op: str, args: dict[str, Any], limit: float) -> dict[str, Any]:
        self._check_alive(op)
        self._next_id += 1
        request_id = self._next_id
        try:
            payload = (json.dumps({"id": request_id, "session": self.session_id, "op": op, "args": args},
                                  ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise UsageError(f"Worker args must be JSON serializable: {exc}") from exc
        if time.monotonic() >= limit:
            raise self._error("BRIDGE_TIMEOUT", "Request deadline expired before send", op,
                              id=request_id, stage="send", request_sent=False, outcome_unknown=False)
        result_queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)
        worker = self._worker
        max_bytes = self.max_response_bytes

        def exchange() -> None:
            try:
                # A fake or unbuffered pipe can perform partial writes.
                remaining = memoryview(payload)
                while remaining:
                    written = worker.stdin.write(remaining)
                    if not written:
                        raise BrokenPipeError("Worker stdin made no progress")
                    remaining = remaining[written:]
                worker.stdin.flush()
                line = worker.stdout.readline(max_bytes + 1)
                result_queue.put(("line", line))
            except (OSError, ValueError, TypeError) as exc:
                result_queue.put(("io_error", str(exc)))

        # One pipe worker per session. The session lock keeps one request in
        # flight, and every exchange owns its reply queue even on timeout.
        if self._io_tasks is None:
            tasks = queue.SimpleQueue()

            def serve_io() -> None:
                while (task := tasks.get()) is not None:
                    task()
                    del task

            self._io_thread = threading.Thread(target=serve_io, name=f"native-io-{self._directory_id}", daemon=True)
            self._io_thread.start()
            self._io_tasks = tasks
        try:
            self._io_tasks.put(exchange)
            kind, raw = result_queue.get(timeout=max(0.0, limit - time.monotonic()))
        except queue.Empty:
            self._break("BRIDGE_TIMEOUT", "Native worker response deadline expired", op, request_id,
                        stage="io")
        except BaseException:
            self._state = "broken"
            self._dispose(abort=True)
            raise
        if kind == "io_error" or raw == b"":
            self._break("BRIDGE_CRASHED", "Native worker pipe closed or failed", op, request_id,
                        io_error=raw if kind == "io_error" else None)
        try:
            response = self._parse_response(raw, request_id, op)
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            self._break("bridge_invalid_response", f"Invalid worker response: {exc}", op, request_id)
        if not response["ok"]:
            error = response["error"]
            raise self._error(error["code"], error["message"], op, id=request_id,
                              phase=error["phase"], retryable=error["retryable"], native_error=dict(error),
                              response=response, request_sent=True, outcome_unknown=False)
        return response

    def _parse_response(self, raw: bytes, request_id: int, op: str) -> dict[str, Any]:
        if not isinstance(raw, bytes) or len(raw) > self.max_response_bytes or not raw.endswith(b"\n"):
            raise ValueError("response must be a bounded, newline-terminated UTF-8 JSON line")
        response = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
        if not isinstance(response, dict):
            raise ValueError("response must be an object")
        if type(response.get("id")) is not int or response["id"] != request_id:
            raise ValueError("response id does not match request")
        if type(response.get("ok")) is not bool:
            raise ValueError("response ok must be boolean")
        if "operation" in response and response["operation"] != op:
            raise ValueError("response operation does not match request")
        if response["ok"]:
            if response.get("operation") != op or not isinstance(response.get("data"), dict):
                raise ValueError("success response requires matching operation and object data")
            if response.get("error") is not None or "duration_ms" not in response:
                raise ValueError("success response requires null error and duration_ms")
        else:
            error = response.get("error")
            if not isinstance(error, dict) or any(not isinstance(error.get(key), str) or not error[key]
                                                  for key in ("code", "phase", "message")):
                raise ValueError("failure response requires structured code/phase/message")
            if type(error.get("retryable")) is not bool:
                raise ValueError("failure retryable must be boolean")
        if "duration_ms" in response:
            duration = response["duration_ms"]
            if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
                raise ValueError("duration_ms must be finite and nonnegative")
        return response

    def _break(self, code: str, message: str, op: str, request_id: int, **details: Any) -> None:
        returncode = self._worker.poll()
        if code == "BRIDGE_CRASHED":
            self._crash_counter += 1
        self._state = "broken"
        self._dispose(abort=True)
        raise self._error(code, message, op, id=request_id, returncode=returncode,
                          request_sent=True, outcome_unknown=True, **details)

    def prepare(self, algo: str, *, libs: str = "BasePackage;PowerCV;",
                timeout: float | None = None, **kwargs: Any) -> dict[str, Any]:
        """Create camera/detector/algo once; subsequent run_case reuses them."""
        return self.request("eval.prepare", algo=algo, libs=libs, timeout=timeout, **kwargs)["data"]

    def run_case(
        self,
        *,
        params: dict[str, Any] | None = None,
        image: str | Path | None = None,
        wait_ms: int = 2500,
        out: str | Path | None = None,
        links: dict[str, Any] | None = None,
        full_shape: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"wait_ms": int(wait_ms), "full_shape": bool(full_shape)}
        if params is not None:
            args["params"] = {str(k): v for k, v in params.items()}
        if image is not None:
            args["image"] = str(image)
        if out is not None:
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            args["out"] = str(out)
        if links is not None:
            args["links"] = {str(k): v for k, v in links.items()}
        return self.request("eval.run", timeout=timeout, **args)["data"]

    def close_eval(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self.request("eval.close", timeout=timeout)["data"]

    def poll_events(self, *, max_events: int = 64, timeout: float | None = None) -> dict[str, Any]:
        return self.request("events.poll", max_events=int(max_events), timeout=timeout)["data"]

    def save_project(self, path: str | Path, *, timeout: float | None = None) -> dict[str, Any]:
        return self.request("project-save", path=str(path), timeout=timeout)["data"]

    def schema_probe(self, factory: str, *, timeout: float | None = None) -> dict[str, Any]:
        return self.request("schema-probe", factory=factory, timeout=timeout)["data"]

    def reset(self, *, timeout: float | None = None, deadline: float | None = None) -> None:
        """Explicit restart, with a new fingerprint and empty worker state; no replay."""
        limit = self._limit(timeout, deadline)
        self._acquire(limit, "session-reset")
        try:
            self._dispose(abort=self._state != "open")
            self._state = "new"
            self._open_response = None
            self._start(limit)
        finally:
            self._lock.release()

    def close(self) -> None:
        """Idempotent EOF shutdown; terminate/kill only this worker if needed."""
        with self._lock:
            if self._state == "closed":
                return
            self._state = "closed"
            self._dispose(abort=False)

    def _dispose(self, *, abort: bool) -> None:
        worker, thread = self._worker, self._io_thread
        self._worker = None
        self._io_thread = None
        if self._io_tasks is not None:
            self._io_tasks.put(None)
            self._io_tasks = None
        end = time.monotonic() + self.close_timeout
        if worker is not None:
            try:
                # Never close a buffered stdin while an IO thread owns its lock.
                if abort:
                    if worker.poll() is None:
                        worker.terminate()
                elif worker.stdin is not None:
                    worker.stdin.close()  # EOF lets the worker run MVP_Clear.
                try:
                    worker.wait(timeout=max(0.0, (end - time.monotonic()) / 2))
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=max(0.0, end - time.monotonic()))
            except (OSError, ValueError, subprocess.TimeoutExpired):
                # Cleanup must not replace the original protocol/runtime failure.
                pass
            if thread is not None:
                thread.join(timeout=max(0.0, end - time.monotonic()))
            if thread is None or not thread.is_alive():
                for stream in (worker.stdin, worker.stdout):
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None
