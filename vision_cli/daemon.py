"""Persistent loopback HTTP daemon for vision_cli and background Connect-Only collectors."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

from . import progress_channel
from .buffer_store import CollectorConfig, ConnectOnlyCollector, sanitize_project_key
from .event_bus import EventBus, validate_request_id
from .config import RuntimeConfig
from .job_manager import JobManager, TERMINAL_STATUSES as JOB_TERMINAL_STATUSES
from .job_store import JobStore, validate_job_id
from .native_session import NativeSessionRegistry
from .errors import CliError, ConflictError, RuntimeFailure, UsageError

DAEMON_STATE_FILENAME = "vcli_daemon.json"
_DETACHED_PROCS: list[subprocess.Popen[Any]] = []


def compute_code_fingerprint() -> str:
    """Compute a fast deterministic hash of vision_cli source files (or executable mtime when frozen)."""
    if getattr(sys, "frozen", False):
        try:
            st = Path(sys.executable).resolve().stat()
            return f"frozen:{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            return "frozen"
    pkg_root = Path(__file__).resolve().parent
    h = hashlib.sha1()
    for p in sorted(pkg_root.rglob("*.py")):
        try:
            st = p.stat()
            rel = p.relative_to(pkg_root).as_posix()
            h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()[:16]


def _reap_detached_procs() -> None:
    _DETACHED_PROCS[:] = [p for p in _DETACHED_PROCS if p.poll() is None]


def daemon_dir(cfg: RuntimeConfig) -> Path:
    return (cfg.state_dir / "daemon").resolve()


def daemon_state_path(cfg: RuntimeConfig) -> Path:
    return daemon_dir(cfg) / DAEMON_STATE_FILENAME


def daemon_lock_path(cfg: RuntimeConfig) -> Path:
    return daemon_dir(cfg) / "daemon.lock"


def last_request_path(cfg: RuntimeConfig) -> Path:
    """Path of the best-effort ``<state_dir>/daemon/last_request.json`` hint."""
    return daemon_dir(cfg) / "last_request.json"


def write_last_request(
    cfg: RuntimeConfig,
    request_id: str,
    argv: list[str] | tuple[str, ...],
    *,
    started_at: str | None = None,
    pid: int | None = None,
) -> Path | None:
    """Record the most recent daemon-routed ``--progress`` request.

    This is a discovery hint for tools such as Tune Lab: it lets a client find
    the request id that was just launched without parsing stderr. The write is
    atomic (temp file + ``os.replace``) and best effort; failures return
    ``None`` and never affect command execution.
    """
    try:
        data = {
            "request_id": str(request_id),
            "argv": [str(item) for item in argv],
            "started_at": str(started_at or _utc_iso()),
            "pid": int(pid if pid is not None else os.getpid()),
        }
        path = last_request_path(cfg)
        _atomic_write_json(path, data)
        return path
    except Exception:  # pragma: no cover - discovery hint only
        return None


def acquire_daemon_lock(cfg: RuntimeConfig) -> Path:
    """Take an exclusive on-disk daemon lock; stale PIDs are reclaimed."""
    path = daemon_lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            owner = int(path.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            owner = 0
        if owner > 0 and is_pid_alive(owner):
            raise ConflictError(
                f"已有常驻 daemon 在运行 (pid={owner})，拒绝重复启动",
                details={"pid": owner, "lock": str(path)},
            )
        try:
            path.unlink()
        except OSError:
            pass
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ConflictError("并发启动 daemon 失败：锁文件已存在", details={"lock": str(path)}) from exc
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)
    return path


def release_daemon_lock(path: Path) -> None:
    try:
        if path.is_file() and path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat(timespec="seconds")


def is_pid_alive(pid: int | None) -> bool:
    """Return True if a process ID is currently alive on Windows or POSIX."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return int(code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    # On Linux a reaped-but-not-yet-collected process still answers
    # ``kill(pid, 0)``; treat it as stopped so ``daemon stop`` does not report
    # a false ``stopped=false`` during the exit window.
    if os.path.isdir("/proc"):
        try:
            stat_text = Path(f"/proc/{int(pid)}/stat").read_text(
                encoding="ascii", errors="replace"
            )
            close = stat_text.rfind(")")
            fields = stat_text[close + 2 :].split()
            if fields and fields[0] == "Z":
                return False
        except (OSError, ValueError):
            pass
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_daemon_state(cfg: RuntimeConfig) -> dict[str, Any] | None:
    path = daemon_state_path(cfg)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    token: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["X-VCLI-Token"] = token
    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                raise RuntimeFailure(f"daemon 返回非 JSON 对象: {url}")
            return parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
            msg = err_obj.get("error") or raw
        except ValueError:
            msg = raw or str(exc)
        raise RuntimeFailure(f"daemon HTTP {exc.code}: {msg}", details={"status": exc.code}) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeFailure(f"无法连接 vision_cli daemon ({url}): {exc}") from exc


@dataclass
class _CollectorJob:
    job_id: str
    collector: ConnectOnlyCollector
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    state: str = "created"
    started_at: str = field(default_factory=_utc_iso)
    stopped_at: str | None = None
    last_error: str | None = None

    def snapshot(self) -> dict[str, Any]:
        alive = bool(self.thread and self.thread.is_alive())
        data = self.collector.status_snapshot()
        data.update({
            "job_id": self.job_id,
            "state": "running" if alive else self.state,
            "thread_alive": alive,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "last_error": self.last_error,
        })
        return data


class CollectorManager:
    """Thread-safe lifecycle registry for background Connect-Only collector threads."""

    def __init__(self, cfg: RuntimeConfig) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._jobs: dict[str, _CollectorJob] = {}

    def _job_path(self, job_id: str) -> Path:
        key = sanitize_project_key(job_id)
        return (self.cfg.state_dir / "collector_jobs" / f"{key}.json").resolve()

    def _persist_job(self, job_id: str, spec: CollectorConfig, state: str,
                     last_error: str | None = None) -> None:
        _atomic_write_json(
            self._job_path(job_id),
            {
                "job_id": job_id,
                "state": state,
                "updated_at": _utc_iso(),
                "last_error": last_error,
                "spec": spec.to_dict(),
            },
        )

    def restore_jobs(self) -> list[dict[str, Any]]:
        """Reload jobs persisted as ``running`` after a daemon restart.

        Connect-Only safety is preserved: the restored collector only connects
        and reads; it never starts or stops the host.
        """
        root = (self.cfg.state_dir / "collector_jobs").resolve()
        if not root.is_dir():
            return []
        restored: list[dict[str, Any]] = []
        for path in sorted(root.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("state") != "running":
                continue
            spec_data = data.get("spec")
            if not isinstance(spec_data, dict):
                continue
            job_id = str(data.get("job_id") or path.stem)
            try:
                spec = CollectorConfig.from_dict(spec_data)
                snap = self.start_job(spec, job_id=job_id, initial_cycle=False)
                restored.append({"job_id": job_id, "restored": True, "job": snap})
            except Exception as exc:  # noqa: BLE001 - one bad job must not block others
                restored.append({"job_id": job_id, "restored": False, "error": f"{type(exc).__name__}: {exc}"})
        return restored

    def start_job(
        self,
        spec: CollectorConfig,
        *,
        job_id: str | None = None,
        initial_cycle: bool = True,
    ) -> dict[str, Any]:
        jid = (job_id or sanitize_project_key(spec.project)).strip() or "default"
        collector = ConnectOnlyCollector(self.cfg, spec)
        first_cycle: dict[str, Any] | None = None
        if initial_cycle:
            first_cycle = collector.run_once()

        with self._lock:
            existing = self._jobs.get(jid)
            if existing and existing.thread and existing.thread.is_alive():
                raise ConflictError(
                    f"采集任务 {jid} 已在运行中（请先 collect stop 再重建）",
                    details={"job": existing.snapshot()},
                )
            job = _CollectorJob(job_id=jid, collector=collector, state="running")

            def _loop() -> None:
                poll_s = max(0.05, float(spec.poll_interval_s))
                while not job.stop_event.wait(poll_s):
                    try:
                        collector.run_once()
                    except Exception as exc:
                        job.last_error = f"{type(exc).__name__}: {exc}"
                try:
                    collector.close()
                except Exception:
                    pass
                job.state = "stopped"
                job.stopped_at = _utc_iso()

            thread = threading.Thread(target=_loop, name=f"vcli-collect-{jid}", daemon=True)
            job.thread = thread
            self._jobs[jid] = job
            thread.start()
            self._persist_job(jid, spec, "running")

        snap = job.snapshot()
        if first_cycle is not None:
            snap["initial_cycle"] = first_cycle
        return snap

    def stop_job(self, job_id: str | None = None, *, timeout: float = 3.0) -> dict[str, Any]:
        with self._lock:
            if job_id:
                targets = [self._jobs[job_id]] if job_id in self._jobs else []
                if not targets:
                    raise UsageError(f"未找到采集任务: {job_id}")
            else:
                targets = list(self._jobs.values())

        stopped: list[dict[str, Any]] = []
        for job in targets:
            job.stop_event.set()
            if job.thread and job.thread.is_alive():
                job.thread.join(timeout=timeout)
            if job.state != "stopped":
                job.state = "stopped"
                job.stopped_at = job.stopped_at or _utc_iso()
            try:
                self._persist_job(job.job_id, job.collector.spec, "stopped", job.last_error)
            except OSError:
                pass
            stopped.append(job.snapshot())
        return {"stopped_count": len(stopped), "jobs": stopped}

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [j.snapshot() for j in jobs]


class VcliDaemonServer:
    """In-process multithreaded loopback HTTP server hosting CLI RPC & background collectors."""

    def __init__(
        self,
        cfg: RuntimeConfig,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
        write_state_file: bool = True,
    ) -> None:
        self.cfg = cfg
        self.host = host
        self.requested_port = int(port)
        self.token = token or uuid.uuid4().hex
        self.write_state_file = write_state_file
        self.collectors = CollectorManager(cfg)
        from .edge_monitor import MonitorService
        self.edge_monitor = MonitorService(cfg)
        self.native_sessions = NativeSessionRegistry(cfg)
        self.event_bus = EventBus()
        # Persistent job queue + durable event log (see job_store/job_manager).
        self.job_store = JobStore(cfg.state_dir)
        self.jobs = JobManager(
            self.job_store,
            self._execute_job,
            event_bus=self.event_bus,
        )
        # Job retention (maintenance sweep): keep terminal jobs for at most
        # this many entries / this long. Tests may override before start().
        self.job_retention_count = 100
        self.job_retention_ttl_s: float | None = 7 * 24 * 3600.0
        self.job_recovery: dict[str, Any] = {}
        # SSE heartbeat cadence (tests may lower this).
        self.event_heartbeat_s = 15.0
        # Low-frequency maintenance (tests may shorten this before start()).
        self.maintenance_interval_s = 30.0
        self.retention_interval_s: float | None = None
        # ``None`` means "reuse event_bus.ttl_s"; tests may set an explicit value.
        self.progress_ttl_s: float | None = None
        self.started_monotonic = time.monotonic()
        self.started_at = _utc_iso()
        self.code_fingerprint = compute_code_fingerprint()
        self._rpc_lock = threading.Lock()
        self._rpc_count = 0
        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = threading.Event()
        self._maintenance_thread: threading.Thread | None = None
        self._controls: dict[str, progress_channel.RequestControl] = {}
        self._controls_lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self.port: int = 0
        self._lock_path: Path | None = None
        self.restored_jobs: list[dict[str, Any]] = []

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        daemon = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: Mapping[str, Any]) -> None:
                raw = json.dumps(dict(body), ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_token(self, query_token: str | None = None) -> bool:
                supplied = self.headers.get("X-VCLI-Token") or query_token or ""
                if not hmac.compare_digest(supplied, daemon.token):
                    self._send_json(401, {"ok": False, "error": "invalid or missing X-VCLI-Token"})
                    return False
                return True

            def _write_chunk(self, payload: bytes) -> None:
                """Write one HTTP/1.1 chunk and flush (SSE streaming)."""
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii") + payload + b"\r\n")
                self.wfile.flush()

            def _stream_events(self, request_id: str, *, after_seq: int = 0) -> None:
                """Stream backlog + live events for ``request_id`` as SSE.

                ``after_seq`` (> 0) replays only events whose ``seq`` is
                strictly greater, letting a client that detected a gap resume
                without duplicating already-seen events.
                """
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    self.wfile.flush()
                except OSError:
                    return

                heartbeat_s = max(0.05, float(daemon.event_heartbeat_s))
                poll_s = min(heartbeat_s, 0.5)
                sent_done = False
                last_ping = time.monotonic()

                def _emit_event(ev: Mapping[str, Any]) -> None:
                    nonlocal sent_done
                    raw = json.dumps(dict(ev), ensure_ascii=False, default=str).encode("utf-8")
                    self._write_chunk(b"data: " + raw + b"\n\n")
                    if ev.get("event") == "done":
                        sent_done = True

                subscription = daemon.event_bus.subscribe(
                    request_id,
                    timeout=poll_s,
                    stop_event=daemon._stop_event,
                    after_seq=after_seq,
                )
                try:
                    for ev in subscription:
                        if ev is None:
                            now = time.monotonic()
                            if now - last_ping >= heartbeat_s:
                                self._write_chunk(b": ping\n\n")
                                last_ping = now
                            continue
                        _emit_event(ev)
                        if sent_done:
                            break
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        subscription.close()
                    except Exception:
                        pass
                    if not sent_done:
                        # The request ended without an explicit ``done`` (for
                        # example daemon shutdown mid-run); synthesize one so
                        # clients always observe a terminal event.
                        synthetic = {
                            "request_id": request_id,
                            "seq": daemon.event_bus.last_seq(request_id) + 1,
                            "event": "done",
                            "data": {
                                "ok": False,
                                "reason": "server_stop" if daemon._stop_event.is_set() else "stream_closed",
                            },
                            "ts": _utc_iso(),
                        }
                        try:
                            _emit_event(synthetic)
                        except OSError:
                            pass
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True

            def _stream_job_events(self, job_id: str, *, after_seq: int = 0) -> None:
                """Stream durable job events (backlog + live tail) as SSE.

                The tail is sourced from ``events.jsonl`` rather than memory, so
                a daemon restart neither loses events nor breaks a reconnect.
                ``after_seq`` replays only ``seq > after_seq``.
                """
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    self.wfile.flush()
                except OSError:
                    return

                heartbeat_s = max(0.05, float(daemon.event_heartbeat_s))
                poll_s = min(heartbeat_s, 0.25)
                last_seq = max(0, int(after_seq or 0))
                sent_done = False
                last_ping = time.monotonic()
                try:
                    while not daemon._stop_event.is_set():
                        job = daemon.job_store.get(job_id)
                        if job is None:
                            break
                        events = daemon.job_store.read_events(job_id, after_seq=last_seq)
                        if events:
                            for ev in events:
                                raw = json.dumps(
                                    dict(ev), ensure_ascii=False, default=str
                                ).encode("utf-8")
                                self._write_chunk(b"data: " + raw + b"\n\n")
                                last_seq = int(ev.get("seq") or last_seq)
                                if str(ev.get("event")) == "done":
                                    sent_done = True
                                    break
                            last_ping = time.monotonic()
                            if sent_done:
                                break
                            continue
                        status = str(job.get("status") or "")
                        if status in JOB_TERMINAL_STATUSES:
                            # Repair the narrow crash window between persisting
                            # a terminal status and appending ``done``.
                            daemon.job_store.ensure_done_event(
                                job_id,
                                {
                                    "ok": status == "succeeded",
                                    "status": status,
                                    "reason": "terminal_repair",
                                },
                            )
                            repaired = daemon.job_store.read_events(
                                job_id, after_seq=last_seq
                            )
                            if repaired:
                                continue
                            # The client already consumed ``done`` (after_seq at
                            # or past it): close without fabricating a new one.
                            break
                        now = time.monotonic()
                        if now - last_ping >= heartbeat_s:
                            self._write_chunk(b": ping\n\n")
                            last_ping = now
                        if daemon._stop_event.wait(poll_s):
                            break
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True

            def _drain_body(self, limit: int = 8 * 1024 * 1024) -> None:
                """Consume any unread request body before closing/keep-alive.

                A keep-alive socket closed with unread receive data is reset
                instead of gracefully finished on Windows, which can discard
                the response we just wrote (``WinError 10053`` on the client).
                Early rejections (auth failure, ``/v1/stop``) therefore drain
                the body first. Oversized bodies are not drained; the handler
                sets ``close_connection`` so the reset only affects that
                request.
                """
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0:
                    return
                if length > limit:
                    self.close_connection = True
                    return
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8"))
                except ValueError as exc:
                    raise UsageError(f"非法 JSON 请求体: {exc}") from exc
                if not isinstance(data, dict):
                    raise UsageError("请求体必须是 JSON 对象")
                return data

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query, keep_blank_values=True)
                if path == "/v1/health":
                    self._send_json(200, daemon.health_snapshot())
                    return
                # Browser EventSource cannot set headers; allow ?token= for
                # the SSE endpoints only (header still wins when present).
                job_events_match = re.fullmatch(r"/v1/jobs/([^/]+)/events", path)
                is_sse = path == "/v1/events" or job_events_match is not None
                query_token = (query.get("token") or [None])[0] if is_sse else None
                if not self._check_token(query_token):
                    return
                if path == "/v1/events":
                    raw_request_id = (query.get("request_id") or [""])[0]
                    try:
                        request_id = validate_request_id(raw_request_id)
                    except UsageError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    after_seq = 0
                    raw_after = (query.get("after_seq") or [""])[0]
                    if str(raw_after).strip():
                        try:
                            after_seq = int(str(raw_after).strip())
                        except ValueError:
                            # Choice: invalid after_seq is a hard 400 rather
                            # than silently replaying from the beginning.
                            self._send_json(
                                400,
                                {"ok": False, "error": f"after_seq 必须是非负整数: {raw_after!r}"},
                            )
                            return
                        if after_seq < 0:
                            self._send_json(
                                400,
                                {"ok": False, "error": f"after_seq 必须是非负整数: {raw_after!r}"},
                            )
                            return
                    if not daemon.event_bus.has_request(request_id):
                        # Choice: unknown/expired request ids return 404 rather
                        # than an open stream that never emits a terminal event.
                        self._send_json(
                            404,
                            {"ok": False, "error": f"unknown or expired request_id: {request_id}"},
                        )
                        return
                    self._stream_events(request_id, after_seq=after_seq)
                    return
                if path == "/v1/jobs":
                    raw_status = (query.get("status") or [""])[0].strip() or None
                    limit: int | None = None
                    raw_limit = (query.get("limit") or [""])[0].strip()
                    if raw_limit:
                        try:
                            limit = int(raw_limit)
                        except ValueError:
                            self._send_json(
                                400, {"ok": False, "error": f"limit 必须是非负整数: {raw_limit!r}"}
                            )
                            return
                        if limit < 0:
                            self._send_json(
                                400, {"ok": False, "error": f"limit 必须是非负整数: {raw_limit!r}"}
                            )
                            return
                    # Incremental/batch mode: ``ids``/``since`` opt into the
                    # memory-only snapshot response. Without them the legacy
                    # shape is preserved for existing clients.
                    raw_ids = (query.get("ids") or [""])[0].strip()
                    ids: list[str] | None = None
                    if raw_ids:
                        ids = []
                        for part in raw_ids.split(","):
                            part = part.strip()
                            if not part:
                                continue
                            try:
                                ids.append(validate_job_id(part))
                            except UsageError as exc:
                                self._send_json(400, {"ok": False, "error": str(exc)})
                                return
                        if not ids:
                            self._send_json(
                                400, {"ok": False, "error": "ids 必须包含至少一个 job_id"}
                            )
                            return
                    raw_since = (query.get("since") or [""])[0].strip()
                    since: int | None = None
                    if raw_since:
                        try:
                            since = int(raw_since)
                        except ValueError:
                            self._send_json(
                                400,
                                {"ok": False, "error": f"since 必须是非负整数: {raw_since!r}"},
                            )
                            return
                        if since < 0:
                            self._send_json(
                                400,
                                {"ok": False, "error": f"since 必须是非负整数: {raw_since!r}"},
                            )
                            return
                    if since is not None or ids is not None:
                        jobs, version, unchanged = daemon.jobs.query_jobs(
                            status=raw_status, ids=ids, since=since, limit=limit
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "data": {
                                    "jobs": jobs,
                                    "version": version,
                                    "next_poll_ms": daemon.jobs.next_poll_ms(),
                                    "unchanged": unchanged,
                                },
                            },
                        )
                        return
                    jobs = daemon.jobs.list_jobs(status=raw_status, limit=limit)
                    self._send_json(200, {"ok": True, "count": len(jobs), "jobs": jobs})
                    return
                if job_events_match is not None:
                    try:
                        job_id = validate_job_id(job_events_match.group(1))
                    except UsageError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    after_seq = 0
                    raw_after = (query.get("after_seq") or [""])[0]
                    if str(raw_after).strip():
                        try:
                            after_seq = int(str(raw_after).strip())
                        except ValueError:
                            self._send_json(
                                400,
                                {"ok": False, "error": f"after_seq 必须是非负整数: {raw_after!r}"},
                            )
                            return
                        if after_seq < 0:
                            self._send_json(
                                400,
                                {"ok": False, "error": f"after_seq 必须是非负整数: {raw_after!r}"},
                            )
                            return
                    if daemon.jobs.get(job_id) is None:
                        self._send_json(
                            404, {"ok": False, "error": f"unknown job_id: {job_id}"}
                        )
                        return
                    self._stream_job_events(job_id, after_seq=after_seq)
                    return
                job_match = re.fullmatch(r"/v1/jobs/([^/]+)", path)
                if job_match is not None:
                    try:
                        job_id = validate_job_id(job_match.group(1))
                    except UsageError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    job = daemon.jobs.get(job_id)
                    if job is None:
                        self._send_json(
                            404, {"ok": False, "error": f"unknown job_id: {job_id}"}
                        )
                        return
                    raw = json.dumps(
                        {"ok": True, "job": job},
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8")
                    etag = '"' + hashlib.sha1(raw).hexdigest() + '"'
                    if_none_match = self.headers.get("If-None-Match") or ""
                    matched = False
                    for token in if_none_match.split(","):
                        token = token.strip()
                        if not token:
                            continue
                        if token == "*":
                            matched = True
                            break
                        if token.startswith("W/"):
                            token = token[2:].strip()
                        if token == etag:
                            matched = True
                            break
                    if matched:
                        # Conditional GET: representation is byte-identical.
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/v1/status":
                    self._send_json(200, daemon.status_snapshot())
                    return
                if path == "/v1/collect/status":
                    self._send_json(200, {"ok": True, "jobs": daemon.collectors.list_jobs()})
                    return
                if path == "/v1/edge-monitor":
                    self._send_json(200, daemon.edge_monitor.status())
                    return
                if path == "/v1/native/status":
                    self._send_json(200, {"ok": True, "sessions": daemon.native_sessions.status()})
                    return
                self._send_json(404, {"ok": False, "error": f"unknown endpoint: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_token():
                    # Drain before returning: the 401 response must not race a
                    # socket reset caused by the unread request body.
                    self._drain_body()
                    return
                try:
                    if self.path == "/v1/stop":
                        self._drain_body()
                        self._send_json(200, {"ok": True, "stopping": True, "pid": os.getpid()})
                        threading.Thread(target=daemon.shutdown, daemon=True).start()
                        return
                    payload = self._read_json()
                    post_path = urlsplit(self.path).path
                    if post_path in ("/v1/edge-monitor/start", "/v1/edge-monitor/stop"):
                        result = daemon.edge_monitor.control(post_path.rsplit("/", 1)[1], payload["project"])
                        self._send_json(200, result)
                        return
                    if post_path == "/v1/jobs":
                        argv = payload.get("argv")
                        if (
                            not isinstance(argv, list)
                            or not argv
                            or not all(isinstance(x, str) for x in argv)
                        ):
                            raise UsageError("/v1/jobs 需要非空字符串数组 argv")
                        resources = payload.get("resources") or []
                        if not isinstance(resources, list) or not all(
                            isinstance(x, str) for x in resources
                        ):
                            raise UsageError("/v1/jobs resources 必须是字符串数组")
                        job = daemon.jobs.submit(
                            argv,
                            priority=payload.get("priority", 0),
                            resources=resources,
                            max_retries=payload.get("max_retries", 0),
                            request_id=payload.get("request_id"),
                            operation=payload.get("operation"),
                            idempotent=bool(payload.get("idempotent", False)),
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "job_id": job["job_id"],
                                "request_id": job["request_id"],
                                "status": job["status"],
                                "priority": job["priority"],
                                "resources": job["resources"],
                            },
                        )
                        return
                    job_control = re.fullmatch(r"/v1/jobs/([^/]+)/control", post_path)
                    if job_control is not None:
                        try:
                            job_id = validate_job_id(job_control.group(1))
                        except UsageError as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                        if daemon.jobs.get(job_id) is None:
                            self._send_json(
                                404, {"ok": False, "error": f"unknown job_id: {job_id}"}
                            )
                            return
                        action = str(payload.get("action") or "").strip().lower()
                        receipt = daemon.jobs.apply_control(job_id, action)
                        if receipt.get("terminal"):
                            self._send_json(
                                409,
                                {"ok": False, "job_id": job_id, **receipt},
                            )
                            return
                        self._send_json(200, {"ok": True, "job_id": job_id, **receipt})
                        return
                    if self.path == "/v1/control":
                        action = str(payload.get("action") or "").strip().lower()
                        if action not in ("pause", "resume", "cancel"):
                            self._send_json(
                                400,
                                {"ok": False, "error": "action 必须为 pause / resume / cancel"},
                            )
                            return
                        try:
                            control_id = validate_request_id(payload.get("request_id"))
                        except UsageError as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                        status_code, body = daemon.apply_control(control_id, action)
                        self._send_json(status_code, body)
                        return
                    if self.path == "/v1/rpc":
                        argv = payload.get("argv")
                        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                            raise UsageError("/v1/rpc 需要字符串数组 argv")
                        stdin_txt = payload.get("stdin_text")
                        progress_file = payload.get("progress_file")
                        request_id = payload.get("request_id")
                        res = daemon.execute_cli(
                            argv,
                            stdin_text=str(stdin_txt) if stdin_txt is not None else None,
                            progress_file=str(progress_file) if progress_file is not None else None,
                            request_id=str(request_id) if request_id is not None else None,
                        )
                        self._send_json(200, res)
                        return
                    if self.path == "/v1/collect/start":
                        spec = CollectorConfig(
                            project=str(payload.get("project") or ""),
                            url=payload.get("url"),
                            snap_comp=payload.get("snap_comp"),
                            image_attr=str(payload.get("image_attr") or "输出图像"),
                            attrs=list(payload.get("attrs") or []),
                            wait=float(payload.get("wait") or 0.0),
                            sync_comp=payload.get("sync_comp"),
                            status_attr=payload.get("status_attr"),
                            ng_values=list(payload.get("ng_values") or []),
                            ok_values=list(payload.get("ok_values") or []),
                            sample_interval_s=float(payload.get("sample_interval_s", 2.0)),
                            poll_interval_s=float(payload.get("poll_interval_s", 0.5)),
                            watch_dirs=list(payload.get("watch_dirs") or []),
                            min_file_age_s=float(payload.get("min_file_age_s", 0.15)),
                            require_running=bool(payload.get("require_running", True)),
                            max_items=payload.get("max_items"),
                            max_bytes=payload.get("max_bytes"),
                            run_id=payload.get("run_id"),
                            sources=list(payload.get("sources") or []),
                        )
                        job = daemon.collectors.start_job(
                            spec,
                            job_id=payload.get("job_id"),
                            initial_cycle=bool(payload.get("initial_cycle", True)),
                        )
                        self._send_json(200, {"ok": True, "job": job})
                        return
                    if self.path == "/v1/collect/stop":
                        res = daemon.collectors.stop_job(payload.get("job_id"))
                        self._send_json(200, {"ok": True, **res})
                        return
                    if self.path == "/v1/native/open":
                        session_id = str(payload.get("session_id") or "default")
                        options: dict[str, Any] = {
                            "local": bool(payload.get("local", True)),
                            "serve_supported": bool(payload.get("serve_supported", True)),
                        }
                        if payload.get("timeout") is not None:
                            options["timeout"] = float(payload["timeout"])
                        if isinstance(payload.get("command"), list):
                            options["command"] = [str(x) for x in payload["command"]]
                        res = daemon.native_sessions.open(session_id, **options)
                        self._send_json(200, {"ok": True, "session": res})
                        return
                    if self.path == "/v1/native/request":
                        session_id = str(payload.get("session_id") or "default")
                        op = str(payload.get("op") or "")
                        args = payload.get("args") or {}
                        if not isinstance(args, dict):
                            raise UsageError("native request args 必须是 JSON 对象")
                        timeout = float(payload["timeout"]) if payload.get("timeout") is not None else None
                        response = daemon.native_sessions.request(session_id, op, args, timeout=timeout)
                        self._send_json(200, {"ok": True, "response": response})
                        return
                    if self.path == "/v1/native/close":
                        res = daemon.native_sessions.close(str(payload.get("session_id") or "default"))
                        self._send_json(200, {"ok": True, **res})
                        return
                    self._send_json(404, {"ok": False, "error": f"unknown endpoint: {self.path}"})
                except CliError as exc:
                    self._send_json(
                        400 if exc.returncode in (2, 4) else 409 if exc.returncode == 3 else 500,
                        {"ok": False, "returncode": exc.returncode, "phase": exc.phase, "error": str(exc), "data": exc.details},
                    )
                except Exception as exc:
                    self._send_json(500, {"ok": False, "returncode": 5, "phase": "internal", "error": f"{type(exc).__name__}: {exc}"})

        return _Handler

    def health_snapshot(self) -> dict[str, Any]:
        from . import elevate

        return {
            "ok": True,
            "pid": os.getpid(),
            "is_admin": elevate.is_admin(),
            "host": self.host,
            "port": self.port,
            "started_at": self.started_at,
            "uptime_s": round(time.monotonic() - self.started_monotonic, 2),
            "rpc_count": self._rpc_count,
            "collector_count": len(self.collectors.list_jobs()),
        }

    def status_snapshot(self) -> dict[str, Any]:
        data = self.health_snapshot()
        data.update({
            "bin_dir": str(self.cfg.bin_dir),
            "project_dir": str(self.cfg.project_dir),
            "state_dir": str(self.cfg.state_dir),
            "code_fingerprint": self.code_fingerprint,
            "collectors": self.collectors.list_jobs(),
            "restored_jobs": list(self.restored_jobs),
            "native_sessions": self.native_sessions.status(),
            # Capability negotiation: old clients simply ignore these fields;
            # new clients skip the SSE attempt when ``event_stream`` is absent.
            "event_stream": True,
            "event_stream_version": 1,
            "active_requests": self.active_requests(),
            # Finished-but-retained requests (within the event bus TTL) so a
            # discovery client can attach/replay a run that just completed.
            "recent_requests": self.recent_requests(),
            # Persistent job queue capability + recent snapshots.
            "job_stream": True,
            "job_stream_version": 1,
            "job_count": len(self.jobs.list_jobs()),
            "active_jobs": self.jobs.active_jobs(),
            "recent_jobs": self.jobs.list_jobs(limit=20),
            "job_recovery": dict(self.job_recovery),
        })
        return data

    # ---- control plane ---------------------------------------------------
    def active_requests(self) -> list[dict[str, Any]]:
        """Return in-flight request snapshots merged with control state."""
        rows = self.event_bus.active_requests()
        with self._controls_lock:
            controls = {rid: ctrl for rid, ctrl in self._controls.items()}
        for row in rows:
            control = controls.get(str(row.get("request_id") or ""))
            if control is not None:
                row["control_state"] = control.state
                row["status"] = control.state
                row["cancelled"] = control.is_cancelled()
            elif row.get("status") is None:
                row["status"] = "running"
        # Controls registered before the first event are still active.
        seen = {str(row.get("request_id") or "") for row in rows}
        for rid, control in controls.items():
            if rid in seen:
                continue
            status = self.event_bus.status(rid) or {}
            rows.append({
                "request_id": rid,
                "status": control.state,
                "control_state": control.state,
                "subscribers": int(status.get("subscribers") or 0),
                "buffered": int(status.get("buffered") or 0),
                "last_seq": int(status.get("last_seq") or 0),
                "cancelled": control.is_cancelled(),
            })
        return rows

    def recent_requests(self) -> list[dict[str, Any]]:
        """Return finished requests retained within the event bus TTL."""
        return self.event_bus.recent_requests()

    def register_control(self, request_id: str) -> progress_channel.RequestControl:
        """Create the control state for one RPC request (idempotent)."""
        rid = str(request_id)
        created = False
        with self._controls_lock:
            control = self._controls.get(rid)
            if control is None:
                control = progress_channel.RequestControl(rid, event_bus=self.event_bus)
                self._controls[rid] = control
                created = True
        if created:
            control.mark_running()
        return control

    def _adopt_control(
        self, request_id: str, control: progress_channel.RequestControl
    ) -> None:
        """Register an externally supplied control (persistent job) idempotently."""
        rid = str(request_id)
        with self._controls_lock:
            self._controls.setdefault(rid, control)

    def get_control(self, request_id: str) -> progress_channel.RequestControl | None:
        with self._controls_lock:
            return self._controls.get(str(request_id))

    def drop_control(self, request_id: str) -> None:
        with self._controls_lock:
            self._controls.pop(str(request_id), None)

    def apply_control(self, request_id: str, action: str) -> tuple[int, dict[str, Any]]:
        """Apply pause/resume/cancel; returns ``(http_status, body)``.

        * unknown request id -> ``404``
        * request already finished (retained in the event bus TTL) -> ``409``
        * terminal control state (cancelled/finished) -> ``409``
        * otherwise ``200`` with the new state
        """
        rid = str(request_id)
        control = self.get_control(rid)
        if control is None:
            state = self.event_bus.status(rid)
            if state is None:
                return 404, {
                    "ok": False,
                    "request_id": rid,
                    "error": f"unknown request_id: {rid}",
                }
            if state.get("finished"):
                return 409, {
                    "ok": False,
                    "request_id": rid,
                    "error": "request already finished",
                    "status": state.get("status"),
                }
            return 404, {
                "ok": False,
                "request_id": rid,
                "error": f"request has no control state: {rid}",
            }
        receipt = control.apply(action)
        if receipt.get("terminal"):
            return 409, {"ok": False, "request_id": rid, **receipt}
        return 200, {"ok": True, "request_id": rid, **receipt}

    # ---- maintenance -----------------------------------------------------
    def run_maintenance(
        self,
        *,
        now: float | None = None,
        file_now: float | None = None,
    ) -> dict[str, int]:
        """One low-frequency sweep: event TTL + stale progress files."""
        events_removed = self.event_bus.sweep(now)
        ttl = self.event_bus.ttl_s if self.progress_ttl_s is None else float(self.progress_ttl_s)
        active = {
            str(row.get("request_id") or "")
            for row in self.event_bus.active_requests()
            if row.get("request_id")
        }
        progress_removed = progress_channel.sweep_progress_files(
            self.cfg.state_dir, ttl_s=ttl, now=file_now, keep=active
        )
        try:
            jobs_removed = self.job_store.sweep(
                retain=int(self.job_retention_count),
                ttl_s=self.job_retention_ttl_s,
            )
        except Exception:  # pragma: no cover - retention is best effort
            jobs_removed = 0
        try:
            from . import retention as retention_mod
            retention_result = retention_mod.maybe_run_retention(
                self.cfg,
                interval_s=self.retention_interval_s,
                now_wall=file_now,
            )
        except Exception:  # pragma: no cover - retention is best effort
            retention_result = {"skipped": True, "error": "retention_failed"}
        return {
            "events_removed": events_removed,
            "progress_removed": progress_removed,
            "jobs_removed": jobs_removed,
            "retention": retention_result,
        }

    def _maintenance_loop(self) -> None:
        while not self._stop_event.wait(max(0.01, float(self.maintenance_interval_s))):
            try:
                self.run_maintenance()
            except Exception:  # pragma: no cover - maintenance is best effort
                continue

    def _publish_rpc_terminal(self, request_id: str, env: Mapping[str, Any]) -> None:
        """Publish result/error + terminal ``done`` and retain the backlog for TTL."""
        rc = int(env.get("returncode", 1)) if env else 1
        if env:
            self.event_bus.publish(
                request_id,
                "result",
                {
                    "ok": bool(env.get("ok")),
                    "returncode": rc,
                    "phase": env.get("phase"),
                    "operation": env.get("operation"),
                },
            )
        if rc != 0:
            self.event_bus.publish(
                request_id,
                "error",
                {"returncode": rc, "error": env.get("error") if env else None},
            )
        self.event_bus.publish(request_id, "done", {"ok": rc == 0, "returncode": rc})
        self.event_bus.finish(request_id, "ok" if rc == 0 else "error")

    def _execute_job(self, job: dict[str, Any], control: Any) -> dict[str, Any]:
        """Executor callback wired from :class:`JobManager` to ``execute_cli``."""
        job_id = str(job.get("job_id") or "")
        return self.execute_cli(
            list(job.get("argv") or []),
            request_id=str(job.get("request_id") or job_id) or None,
            control=control,
            job_id=job_id or None,
        )

    def execute_cli(
        self,
        argv: list[str],
        *,
        stdin_text: str | None = None,
        progress_file: str | Path | None = None,
        request_id: str | None = None,
        control: progress_channel.RequestControl | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a CLI subcommand in-process and capture unified envelope + text.

        When ``progress_file`` is supplied, progress lines emitted by the
        command are appended to that request-scoped file (validated to live
        under ``<state_dir>/daemon/progress/``) so the client can tail it while
        the RPC is still running.

        When ``request_id`` is supplied, the command additionally publishes
        ``start`` / ``progress`` / ``result`` / ``error`` / ``done`` events to
        the in-process :class:`EventBus` for ``GET /v1/events`` (SSE).

        Persistent jobs pass ``job_id`` + a pre-built ``control``: progress is
        additionally mirrored to the durable job event log, and the job's
        request id keeps the legacy SSE stream working unchanged.
        """
        from . import cli as cli_mod
        from .envelope import attach_error_meta, attach_write_state

        if job_id is not None:
            validate_job_id(job_id)
            if request_id is None:
                request_id = job_id
        bus_request_id = validate_request_id(request_id) if request_id is not None else None
        cleaned = [x for x in argv if x not in ("--via-daemon", "--local", "--min-json")]
        parser = cli_mod.build_parser()
        try:
            args = parser.parse_args(cleaned)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            env = {
                "ok": False,
                "returncode": code,
                "operation": "cli.parse",
                "phase": "parse",
                "data": {},
                "error": "参数解析失败",
            }
            if bus_request_id:
                self.event_bus.publish(bus_request_id, "start", {"operation": "cli.parse", "argv": cleaned})
                self._publish_rpc_terminal(bus_request_id, env)
            return {
                "envelope": env,
                "text": "",
                "via_daemon": True,
            }

        # RPC handlers rebuild RuntimeConfig from argparse. An elevated daemon
        # need not share its launcher's environment or its default directories.
        for field in ("bin_dir", "project_dir", "state_dir"):
            if not getattr(args, field, None):
                setattr(args, field, str(getattr(self.cfg, field)))
        op = getattr(args, "op", "cli")
        if op in ("daemon.run", "daemon.start", "daemon.stop"):
            env = {
                "ok": False,
                "returncode": 2,
                "operation": op,
                "phase": "parse",
                "data": {},
                "error": f"{op} 必须在本地客户端执行，不能通过 --via-daemon 嵌套转发",
            }
            if bus_request_id:
                self.event_bus.publish(bus_request_id, "start", {"operation": op, "argv": cleaned})
                self._publish_rpc_terminal(bus_request_id, env)
            return {
                "envelope": env,
                "text": "",
                "via_daemon": True,
            }

        if bus_request_id:
            self.event_bus.publish(
                bus_request_id,
                "start",
                {"operation": op, "argv": cleaned},
            )

        # ``control`` is registered before ``_rpc_lock`` so a request still
        # waiting behind another RPC is already reachable from ``/v1/control``
        # (it must not 404 merely because execution has not started). The
        # thread-local event/control context is likewise installed early; both
        # are torn down in the outer ``finally`` including pre-lock failures.
        # A persistent job passes its own control object through ``control``.
        context_registered = False
        env: dict[str, Any] = {}
        text_out = ""
        t0 = time.monotonic()
        try:
            progress_path = (
                progress_channel.validate_progress_file(self.cfg.state_dir, progress_file)
                if progress_file is not None
                else None
            )

            if bus_request_id:
                if control is None:
                    control = self.register_control(bus_request_id)
                else:
                    self._adopt_control(bus_request_id, control)
                context_registered = True
                progress_channel.set_event_context(bus_request_id, self.event_bus)
                progress_channel.set_control_context(control)
            if job_id is not None:
                # Progress emitted during this command is mirrored into the
                # durable job event log (events.jsonl / progress.jsonl).
                progress_channel.set_job_context(job_id, self.job_store)

            with self._rpc_lock:
                from . import history_store as hs
                from . import memo_store as ms

                self._rpc_count += 1
                old_stdin = sys.stdin
                if stdin_text is not None:
                    sys.stdin = io.StringIO(stdin_text)
                progress_writer = None
                if progress_path is not None:
                    # Thread-local, per-request: concurrent RPC threads stay isolated.
                    progress_writer = progress_channel.open_file_writer(progress_path)
                    progress_channel.set_writer(progress_writer)
                try:
                    from .runtime_route import use_route

                    route = cli_mod._route_from_args(args)
                    with use_route(route):
                        result = args.handler(args)
                        try:
                            from . import automation as automation_mod

                            result = automation_mod.apply_after(
                                result,
                                args=args,
                                op=op,
                                cfg=cli_mod._cfg_from_args(args),
                                argv=cleaned,
                            )
                        except Exception:
                            pass
                    rc = int(result.returncode)
                    res_data = dict(result.data)
                    try:
                        ms.inject_layered_memo_hints(
                            cli_mod._cfg_from_args(args), op=op, args=args, data=res_data
                        )
                    except Exception:
                        pass
                    env = {
                        "ok": rc == 0,
                        "returncode": rc,
                        "operation": op,
                        "phase": result.phase if rc != 0 else "ok",
                        "data": res_data,
                        "error": result.error,
                    }
                    if result.partial:
                        env["partial"] = True
                    attach_write_state(
                        env, operation=op, data=res_data, returncode=rc,
                        argv=list(argv or []),
                    )
                    text_out = result.text
                except CliError as exc:
                    env = {
                        "ok": False,
                        "returncode": exc.returncode,
                        "operation": op,
                        "phase": exc.phase,
                        "data": exc.details,
                        "error": str(exc),
                        "code": exc.code,
                    }
                    if exc.partial:
                        env["partial"] = True
                    attach_error_meta(
                        env,
                        code=env.get("code"),
                        retryable=getattr(exc, "retryable", None),
                    )
                    attach_write_state(
                        env,
                        operation=op,
                        data=exc.details,
                        returncode=exc.returncode,
                        error_type=type(exc).__name__,
                        argv=list(argv or []),
                    )
                    text_out = str(exc)
                except Exception as exc:
                    env = {
                        "ok": False,
                        "returncode": 5,
                        "operation": op,
                        "phase": "internal",
                        "data": {"exception_type": type(exc).__name__},
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    attach_error_meta(env, code="INTERNAL_ERROR")
                    attach_write_state(
                        env,
                        operation=op,
                        data={"exception_type": type(exc).__name__},
                        returncode=5,
                        error_type=type(exc).__name__,
                        argv=list(argv or []),
                    )
                    text_out = f"{type(exc).__name__}: {exc}"
                finally:
                    sys.stdin = old_stdin
                    if progress_writer is not None:
                        progress_channel.clear_writer()
                        progress_writer.close()

                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
                try:
                    rpc_cfg = cli_mod._cfg_from_args(args)
                except Exception:
                    rpc_cfg = self.cfg
                hs.record_event(
                    rpc_cfg,
                    op=op,
                    dispatch="daemon_rpc",
                    argv=cleaned,
                    args=args,
                    returncode=int(env.get("returncode", 0)),
                    phase=str(env.get("phase") or "ok"),
                    data=env.get("data") if isinstance(env.get("data"), dict) else {},
                    error=env.get("error"),
                    duration_ms=elapsed_ms,
                    output_bytes=hs.estimate_json_bytes(env, compact=("--min-json" in argv)),
                )
                return {"envelope": env, "text": text_out, "via_daemon": True}
        finally:
            try:
                try:
                    if job_id is not None:
                        progress_channel.clear_job_context()
                finally:
                    if context_registered and control is not None:
                        # Publish ``cancelled`` (if requested) before the
                        # terminal ``done`` so ``done`` stays the last event.
                        try:
                            progress_channel.clear_control_context()
                            control.finish()
                            self.drop_control(bus_request_id or "")
                        finally:
                            progress_channel.clear_event_context()
            finally:
                # Always emit a terminal event, including when progress-file
                # validation or control registration fails before the lock.
                if bus_request_id:
                    self._publish_rpc_terminal(bus_request_id, env)

    def start(self) -> dict[str, Any]:
        """Bind loopback socket and begin accepting connections in a background thread."""
        self._lock_path = acquire_daemon_lock(self.cfg)
        try:
            server = ThreadingHTTPServer((self.host, self.requested_port), self._build_handler())
        except Exception:
            release_daemon_lock(self._lock_path)
            self._lock_path = None
            raise
        server.daemon_threads = True
        self._httpd = server
        self.port = int(server.server_address[1])
        if self.write_state_file:
            _atomic_write_json(
                daemon_state_path(self.cfg),
                {
                    "pid": os.getpid(),
                    "host": self.host,
                    "port": self.port,
                    "token": self.token,
                    "started_at": self.started_at,
                    "bin_dir": str(self.cfg.bin_dir),
                    "project_dir": str(self.cfg.project_dir),
                    "state_dir": str(self.cfg.state_dir),
                    "code_fingerprint": self.code_fingerprint,
                    "python": sys.executable,
                },
            )
        serve_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
        serve_thread.start()
        if self._maintenance_thread is None or not self._maintenance_thread.is_alive():
            maintenance = threading.Thread(
                target=self._maintenance_loop,
                name="vcli-daemon-maintenance",
                daemon=True,
            )
            self._maintenance_thread = maintenance
            maintenance.start()
        try:
            self.restored_jobs = self.collectors.restore_jobs()
        except Exception:
            self.restored_jobs = []
        self.edge_monitor.restore()
        try:
            self.job_recovery = self.jobs.recover()
        except Exception as exc:  # pragma: no cover - recovery is best effort
            self.job_recovery = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            self.jobs.start()
        except Exception:  # pragma: no cover - keep the daemon usable
            pass
        return self.status_snapshot()

    def wait_until_stopped(self) -> None:
        while not self._stop_event.wait(0.25):
            pass

    def shutdown(self) -> None:
        """Stop the server, remove metadata, and release the lock exactly once.

        The whole teardown runs under ``_shutdown_lock`` and signals
        ``_shutdown_done`` only after metadata removal. A concurrent caller
        (for example ``daemon_run`` waking on ``_stop_event`` while the
        ``/v1/stop`` handler thread performs teardown) blocks until cleanup is
        complete instead of returning early and letting the process exit with
        a half-removed state file. This is what avoids the double-shutdown /
        zombie / ``stopped=false`` race on POSIX.
        """
        with self._shutdown_lock:
            if self._shutdown_done.is_set():
                return
            self._stop_event.set()
            try:
                maintenance = self._maintenance_thread
                if (
                    maintenance is not None
                    and maintenance.is_alive()
                    and maintenance is not threading.current_thread()
                ):
                    # Wait is already released by _stop_event; bound the join so
                    # a mid-sweep filesystem call can never block shutdown.
                    maintenance.join(timeout=1.0)
                self.edge_monitor.shutdown()
                try:
                    self.collectors.stop_job(None, timeout=2.0)
                except Exception:
                    pass
                try:
                    self.native_sessions.close_all()
                except Exception:
                    pass
                try:
                    # Request cooperative cancellation and give the worker a
                    # bounded window; still-running jobs are reconciled to
                    # ``interrupted`` by recover() on the next startup.
                    self.jobs.stop(timeout=2.0)
                except Exception:
                    pass
                if self._httpd is not None:
                    try:
                        self._httpd.shutdown()
                        self._httpd.server_close()
                    except Exception:
                        pass
                    self._httpd = None
                with self._controls_lock:
                    self._controls.clear()
                if self.write_state_file:
                    st_file = daemon_state_path(self.cfg)
                    try:
                        if st_file.is_file():
                            raw = json.loads(st_file.read_text(encoding="utf-8"))
                            if isinstance(raw, dict) and raw.get("pid") == os.getpid():
                                st_file.unlink()
                    except Exception:
                        pass
                if self._lock_path is not None:
                    release_daemon_lock(self._lock_path)
                    self._lock_path = None
            finally:
                self._shutdown_done.set()


def connect_running_daemon(
    cfg: RuntimeConfig,
    *,
    timeout: float = 1.5,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return ``(state_meta, status_payload)`` if a healthy resident daemon is running."""
    meta = read_daemon_state(cfg)
    if not meta:
        return None
    pid = meta.get("pid")
    host = str(meta.get("host") or "127.0.0.1")
    port = meta.get("port")
    token = str(meta.get("token") or "")
    if not pid or not port or not is_pid_alive(int(pid)):
        return None
    base = f"http://{host}:{int(port)}"
    try:
        status = _http_json(f"{base}/v1/status", token=token, timeout=timeout)
        cur_fp = compute_code_fingerprint()
        daemon_fp = str(status.get("code_fingerprint") or meta.get("code_fingerprint") or "")
        stale_code = bool(daemon_fp and daemon_fp != cur_fp)
        status["client_code_fingerprint"] = cur_fp
        status["stale_code"] = stale_code
        return meta, status
    except RuntimeFailure:
        return None


def connect_for_auto_dispatch(
    cfg: RuntimeConfig,
    *,
    timeout: float = 0.6,
    auto_restart_idle_stale: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Select daemon for auto-dispatch; refresh idle stale daemon or bypass if collectors keep running."""
    live = connect_running_daemon(cfg, timeout=timeout)
    if live is None:
        return None
    meta, status = live
    if not status.get("stale_code"):
        return meta, status

    jobs = status.get("collectors") or []
    active_collectors = any(bool(j.get("thread_alive")) or j.get("state") == "running" for j in jobs)
    if active_collectors:
        # Preserve running background collectors; let current CLI run fresh local code.
        return None
    if auto_restart_idle_stale:
        try:
            stop_daemon_background(cfg, timeout=2.5)
            start_daemon_background(cfg, timeout=5.0)
            live2 = connect_running_daemon(cfg, timeout=timeout)
            if live2 is not None and not live2[1].get("stale_code"):
                return live2
        except Exception:
            return None
    return None


def start_daemon_background(
    cfg: RuntimeConfig,
    *,
    port: int = 0,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Ensure a resident ``vision_cli`` daemon is running in the background."""
    existing = connect_running_daemon(cfg, timeout=1.0)
    if existing is not None:
        meta, status = existing
        if not status.get("stale_code"):
            return {
                "already_running": True,
                "pid": meta["pid"],
                "host": meta["host"],
                "port": meta["port"],
                "job_detached": None,
                "status": status,
            }
        active_collectors = any(
            bool(j.get("thread_alive")) or j.get("state") == "running"
            for j in (status.get("collectors") or [])
        )
        if active_collectors or (cfg.state_dir / "edge_monitor" / "active.json").exists():
            return {
                "already_running": True,
                "pid": meta["pid"],
                "host": meta["host"],
                "port": meta["port"],
                "job_detached": None,
                "stale_code": True,
                "status": status,
            }
        stop_daemon_background(cfg, timeout=3.0)

    # Remove stale metadata file before spawning
    st_file = daemon_state_path(cfg)
    if st_file.is_file():
        try:
            st_file.unlink()
        except OSError:
            pass

    base_cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "vision_cli"]
    cmd = [
        *base_cmd,
        "--no-elevate",
        "--bin-dir",
        str(cfg.bin_dir),
        "--project-dir",
        str(cfg.project_dir),
        "--state-dir",
        str(cfg.state_dir),
        "daemon",
        "run",
        "--port",
        str(int(port)),
    ]

    job_detached = True
    job_note: str | None = None
    creationflags = 0
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        CREATE_NO_WINDOW = 0x08000000
        creationflags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB | CREATE_NO_WINDOW

    stdin_dev = subprocess.DEVNULL
    stdout_dev = subprocess.DEVNULL
    stderr_dev = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=stdin_dev,
            stdout=stdout_dev,
            stderr=stderr_dev,
            close_fds=True,
            creationflags=creationflags,
            start_new_session=(os.name != "nt"),
        )
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 5:
            job_detached = False
            job_note = (
                "当前终端环境的 Windows Job Object 禁止 CREATE_BREAKAWAY_FROM_JOB；"
                "daemon 已启动但受父执行环境生命周期约束。若需彻底跨会话常驻，请在独立桌面终端运行 `python -m vision_cli daemon run`。"
            )
            fallback_flags = 0x00000008 | 0x00000200 | 0x08000000
            proc = subprocess.Popen(
                cmd,
                stdin=stdin_dev,
                stdout=stdout_dev,
                stderr=stderr_dev,
                close_fds=True,
                creationflags=fallback_flags,
            )
        else:
            raise RuntimeFailure(f"拉起常驻 daemon 失败: {exc}") from exc

    _reap_detached_procs()
    _DETACHED_PROCS.append(proc)

    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeFailure(f"daemon 启动后提前退出（returncode={proc.returncode}）")
        live = connect_running_daemon(cfg, timeout=0.6)
        if live is not None:
            meta, status = live
            return {
                "already_running": False,
                "pid": meta["pid"],
                "host": meta["host"],
                "port": meta["port"],
                "job_detached": job_detached,
                "job_lifetime_note": job_note,
                "status": status,
            }
        time.sleep(0.1)

    raise RuntimeFailure(f"等待 daemon 就绪超时（{timeout}s，pid={proc.pid}）")


def stop_daemon_background(cfg: RuntimeConfig, *, timeout: float = 5.0) -> dict[str, Any]:
    """Stop a running resident daemon cleanly via HTTP and verify process exit."""
    st_file = daemon_state_path(cfg)
    live = connect_running_daemon(cfg, timeout=1.0)
    if live is None:
        cleaned_stale = False
        if st_file.is_file():
            try:
                st_file.unlink()
                cleaned_stale = True
            except OSError:
                pass
        return {"was_running": False, "stopped": False, "cleaned_stale_state": cleaned_stale}

    meta, _status = live
    pid = int(meta["pid"])
    base = f"http://{meta['host']}:{int(meta['port'])}"
    _http_json(f"{base}/v1/stop", method="POST", payload={}, token=str(meta["token"]), timeout=2.0)

    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            break
        time.sleep(0.1)

    alive_after = is_pid_alive(pid)
    if not alive_after and st_file.is_file():
        try:
            st_file.unlink()
        except OSError:
            pass
    _reap_detached_procs()
    return {
        "was_running": True,
        "stopped": not alive_after,
        "pid": pid,
        "alive_after": alive_after,
    }


def daemon_http_call(
    cfg: RuntimeConfig,
    path: str,
    *,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    live = connect_running_daemon(cfg, timeout=1.5)
    if live is None:
        raise RuntimeFailure("vision_cli 常驻 daemon 未运行（请先执行 `python -m vision_cli daemon start`）")
    meta, _status = live
    base = f"http://{meta['host']}:{int(meta['port'])}"
    return _http_json(
        f"{base}{path}",
        method=method,
        payload=payload,
        token=str(meta["token"]),
        timeout=timeout,
    )
