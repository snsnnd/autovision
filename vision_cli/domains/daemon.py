"""Daemon lifecycle and Connect-Only collector orchestration commands."""

from __future__ import annotations

import codecs
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, TextIO

from ..buffer_store import CollectorConfig, ConnectOnlyCollector
from ..config import ASSET_ROOT, RuntimeConfig
from ..daemon import (
    VcliDaemonServer,
    connect_running_daemon,
    daemon_http_call,
    daemon_state_path,
    read_daemon_state,
    start_daemon_background,
    stop_daemon_background,
)
from ..elevate import ElevationRequiredError, is_admin
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError


def daemon_status(cfg: RuntimeConfig) -> CommandResult:
    """Inspect resident daemon status, port, uptime, and active collectors."""
    live = connect_running_daemon(cfg, timeout=1.5)
    if live is None:
        stale = read_daemon_state(cfg)
        return CommandResult(
            data={
                "running": False,
                "state_file": str(daemon_state_path(cfg)),
                "stale_metadata": stale,
            },
            text="vision_cli daemon 未运行",
        )
    meta, status = live
    jobs = status.get("collectors") or []
    lines = [
        f"vision_cli daemon 运行中: pid={meta['pid']} http://{meta['host']}:{meta['port']} "
        f"admin={status.get('is_admin')} stale_code={status.get('stale_code', False)} "
        f"uptime={status.get('uptime_s')}s rpc={status.get('rpc_count')} collectors={len(jobs)}"
    ]
    if status.get("stale_code"):
        lines.append("  警告: 磁盘源码已变更（daemon 内存仍为旧版本；无运行采集时下次 CLI 调用将自动热重启，或手动 daemon stop）")
    for job in jobs:
        buf = job.get("buffer") or {}
        lines.append(
            f"  [{job.get('state')}] job={job.get('job_id')} cycles={job.get('cycle_count')} "
            f"records={buf.get('total_records', 0)} ng={buf.get('ng_count', 0)}"
        )
    return CommandResult(
        data={
            "running": True,
            "state_file": str(daemon_state_path(cfg)),
            "pid": meta["pid"],
            "host": meta["host"],
            "port": meta["port"],
            **status,
        },
        text="\n".join(lines),
    )


def daemon_start(cfg: RuntimeConfig, *, port: int = 0, timeout: float = 8.0) -> CommandResult:
    """Start the resident HTTP JSON-RPC daemon in the background (idempotent)."""
    res = start_daemon_background(cfg, port=port, timeout=timeout)
    state_label = "已在运行" if res.get("already_running") else "已启动"
    note = f"\n注意: {res['job_lifetime_note']}" if res.get("job_lifetime_note") else ""
    stale_note = "\n警告: 当前 daemon 仍有运行中采集任务且源码已更新，建议完成后重启 daemon" if res.get("stale_code") else ""
    return CommandResult(
        data=res,
        text=f"vision_cli daemon {state_label}: pid={res['pid']} http://{res['host']}:{res['port']}{note}{stale_note}",
    )


def daemon_stop(cfg: RuntimeConfig, *, timeout: float = 5.0) -> CommandResult:
    """Stop any running collectors cleanly and shut down the resident daemon."""
    res = stop_daemon_background(cfg, timeout=timeout)
    if not res.get("was_running"):
        return CommandResult(data=res, text="vision_cli daemon 当前未运行")
    return CommandResult(
        data=res,
        text=f"vision_cli daemon 已停止 (pid={res['pid']})" if res.get("stopped") else f"daemon 停止超时 (pid={res['pid']})",
    )


def daemon_run(cfg: RuntimeConfig, *, host: str = "127.0.0.1", port: int = 0) -> CommandResult:
    """Run the resident HTTP JSON-RPC daemon in the foreground until stopped or interrupted."""
    server = VcliDaemonServer(cfg, host=host, port=port)
    info = server.start()
    print(
        json.dumps(
            {"event": "daemon_ready", "pid": info["pid"], "host": info["host"], "port": info["port"]},
            ensure_ascii=False,
        ),
        file=sys.stderr,
        flush=True,
    )
    try:
        server.wait_until_stopped()
    finally:
        server.shutdown()
    return CommandResult(
        data={"stopped": True, "pid": info["pid"], "port": info["port"]},
        text=f"vision_cli daemon 已退出 (pid={info['pid']})",
    )


_PROGRESS_POLL_S = 0.05


class _ProgressFileTail:
    """Poll a daemon-written progress file and mirror new lines to a stream.

    Tolerates a not-yet-created file, partial UTF-8 code points and partial
    trailing lines. All write failures are swallowed.
    """

    def __init__(self, path: str | Path, stream: TextIO) -> None:
        self.path = Path(path)
        self.stream = stream
        self._offset = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""
        self._finished = False

    def run(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(_PROGRESS_POLL_S):
            self._drain()
        self.finish()

    def _drain(self, *, final: bool = False) -> None:
        chunk = b""
        try:
            with self.path.open("rb") as handle:
                handle.seek(self._offset)
                chunk = handle.read()
        except OSError:
            # File not created yet (or already cleaned up); keep polling.
            pass
        if chunk:
            self._offset += len(chunk)
            self._pending += self._decoder.decode(chunk, final=False)
        if final:
            self._pending += self._decoder.decode(b"", final=True)
        self._emit_complete_lines()

    def _emit_complete_lines(self) -> None:
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            if line:
                self._write(line)

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._drain(final=True)
        if self._pending:
            self._write(self._pending)
            self._pending = ""

    def _write(self, line: str) -> None:
        try:
            print(line, file=self.stream, flush=True)
        except Exception:
            pass


# SSE tuning knobs (module-level so tests can shorten them).
_SSE_CONNECT_TIMEOUT = 1.5
_SSE_CONNECT_RETRY_S = 0.05
_SSE_READ_TIMEOUT = 60.0
_SSE_DRAIN_S = 1.0


def _drain_progress_file(path: str | Path, stream: TextIO, *, skip: int = 0) -> None:
    """Print progress-file lines, optionally skipping the first ``skip`` lines."""
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index < skip:
                    continue
                text = line.rstrip("\r\n")
                if text:
                    try:
                        print(text, file=stream, flush=True)
                    except Exception:
                        pass
    except OSError:
        pass


class _SseProgressReader:
    """Decode the daemon SSE progress stream and mirror progress lines to stderr.

    The network read runs in a daemon thread so the RPC call can proceed in
    parallel. ``data:`` JSON events of type ``progress``/``log`` are printed;
    heartbeat comments (``: ping``) and blank lines are ignored. The reader
    stops on the terminal ``done`` event, when :meth:`stop` is called, or when
    the RPC returns and the caller stops draining.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        request_id: str,
        stream: TextIO,
        *,
        read_timeout: float = _SSE_READ_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.request_id = request_id
        self.stream = stream
        self.read_timeout = read_timeout
        self._stop = threading.Event()
        self._done = threading.Event()
        self._resp: Any = None
        self._thread: threading.Thread | None = None
        self._print_lock = threading.Lock()
        self.failed = False
        self.error: BaseException | None = None
        self.printed_count = 0

    def open(self) -> bool:
        """Open the SSE connection; returns False on a non-200 response."""
        query = urllib.parse.urlencode({"request_id": self.request_id})
        url = f"{self.base_url}/v1/events?{query}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "text/event-stream",
                "X-VCLI-Token": self.token,
            },
        )
        resp = urllib.request.urlopen(req, timeout=self.read_timeout)
        status = int(getattr(resp, "status", 200) or 200)
        if status != 200:
            try:
                resp.close()
            except Exception:
                pass
            return False
        self._resp = resp
        return True

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="vcli-sse-progress", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        resp = self._resp
        try:
            if resp is None:
                return
            for raw in resp:
                if self._stop.is_set():
                    break
                if isinstance(raw, bytes):
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                else:
                    line = str(raw).rstrip("\r\n")
                if not line or line.startswith(":"):
                    # Heartbeat comment / blank separator: never treated as progress.
                    continue
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    event = json.loads(payload)
                except ValueError as exc:
                    # A malformed frame is a parse failure: let the caller fall
                    # back to the progress file.
                    self.failed = True
                    self.error = exc
                    break
                if not isinstance(event, dict):
                    continue
                kind = event.get("event")
                data = event.get("data")
                if kind in ("progress", "log"):
                    text: Any = None
                    if isinstance(data, dict):
                        text = data.get("line") or data.get("message")
                    elif isinstance(data, str):
                        text = data
                    if text is not None:
                        self._write(str(text))
                        self.printed_count += 1
                elif kind == "error":
                    message = None
                    if isinstance(data, dict):
                        message = data.get("error") or data.get("message")
                    if message:
                        self._write(str(message))
                elif kind == "done":
                    break
        except Exception as exc:  # network / decoding failure
            if not self._stop.is_set():
                self.failed = True
                self.error = exc
        finally:
            self._done.set()
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass

    def _write(self, line: str) -> None:
        with self._print_lock:
            try:
                print(line, file=self.stream, flush=True)
            except Exception:
                pass

    def wait_done(self, timeout: float) -> bool:
        return self._done.wait(timeout)

    def stop(self) -> None:
        self._stop.set()
        try:
            if self._resp is not None:
                self._resp.close()
        except Exception:
            pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _daemon_supports_event_stream(status: dict[str, Any] | None) -> bool:
    """Return True when the daemon advertises SSE event streaming.

    Old daemons omit both fields; the client then skips the SSE attempt and
    goes straight to the progress-file tail instead of paying the connect
    retry window.
    """
    if not isinstance(status, dict):
        return False
    if not bool(status.get("event_stream")):
        return False
    try:
        return int(status.get("event_stream_version") or 0) >= 1
    except (TypeError, ValueError):
        return False


def _open_sse_reader(
    cfg: RuntimeConfig,
    request_id: str,
    stream: TextIO,
) -> _SseProgressReader | None:
    """Try to attach an SSE reader; returns ``None`` when unavailable.

    The daemon must advertise ``event_stream`` in ``/v1/status`` first; this
    avoids a long retry loop against a pre-SSE daemon. The RPC is started in
    parallel by the caller, so the request may not be registered yet: a 404 is
    retried briefly before falling back.
    """
    live = connect_running_daemon(cfg, timeout=1.0)
    if live is None:
        return None
    meta, status = live
    if not _daemon_supports_event_stream(status):
        return None
    base = f"http://{meta['host']}:{int(meta['port'])}"
    reader = _SseProgressReader(base, str(meta.get("token") or ""), request_id, stream)
    deadline = time.monotonic() + max(0.0, _SSE_CONNECT_TIMEOUT)
    while True:
        try:
            if reader.open():
                reader.start()
                return reader
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            # 400/401 are terminal (bad request/token); 404 means the RPC has
            # not registered the request yet, and other codes may be transient.
            if exc.code in (400, 401):
                return None
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(_SSE_CONNECT_RETRY_S)


def daemon_exec(
    cfg: RuntimeConfig,
    argv: list[str],
    *,
    timeout: float = 60.0,
    progress_file: str | Path | None = None,
    request_id: str | None = None,
) -> CommandResult:
    """Execute one vision_cli command in-process via the running resident daemon.

    When ``progress_file`` is given it is forwarded to the server (which
    appends command progress to it) and a background thread tails the file,
    mirroring new lines to ``sys.stderr`` until the RPC response arrives. The
    file is then removed best-effort. stdout/JSON output is untouched.

    When ``request_id`` is given the client prefers the daemon SSE endpoint
    (``GET /v1/events``). The RPC is issued in parallel, the SSE reader mirrors
    ``progress``/``log`` events to ``sys.stderr`` and stops on ``done`` or when
    the RPC returns. If SSE cannot be reached (or fails mid-stream) the client
    falls back to tailing/draining ``progress_file``; command execution and the
    returned envelope are unaffected either way.
    """
    if not argv:
        raise UsageError("daemon exec 需要传入要执行的 CLI 参数（如 `project list`）")
    cleaned = argv[1:] if argv[0] == "--" else argv
    payload: dict[str, Any] = {"argv": cleaned}
    progress_path: Path | None = None
    if progress_file is not None:
        progress_path = Path(progress_file)
        payload["progress_file"] = str(progress_path)
    if request_id:
        payload["request_id"] = str(request_id)
    if any(x in ("-", "--from-stdin") or x.endswith("=-") for x in cleaned) and not sys.stdin.isatty():
        payload["stdin_text"] = sys.stdin.read()

    if not request_id:
        # Historical behavior: synchronous RPC + progress-file tail.
        stop_event = threading.Event()
        tail: _ProgressFileTail | None = None
        tail_thread: threading.Thread | None = None
        if progress_path is not None:
            tail = _ProgressFileTail(progress_path, sys.stderr)
            tail_thread = threading.Thread(
                target=tail.run,
                args=(stop_event,),
                name="vcli-progress-tail",
                daemon=True,
            )
            tail_thread.start()
        try:
            resp = daemon_http_call(
                cfg,
                "/v1/rpc",
                method="POST",
                payload=payload,
                timeout=timeout,
            )
        finally:
            if tail is not None and tail_thread is not None:
                stop_event.set()
                tail_thread.join(timeout=2.0)
                tail.finish()  # idempotent; final lines if the thread did not run
                try:
                    progress_path.unlink()
                except OSError:
                    pass
        return _command_result_from_response(resp)

    return _daemon_exec_with_events(cfg, payload, progress_path, timeout, str(request_id))


def _command_result_from_response(resp: dict[str, Any]) -> CommandResult:
    env = resp.get("envelope") or {}
    return CommandResult(
        data=dict(env.get("data") or {}),
        text=str(resp.get("text") or ""),
        returncode=int(env.get("returncode", 0)),
        phase=str(env.get("phase") or "ok"),
        error=env.get("error"),
        partial=bool(env.get("partial", False)),
    )


def _daemon_exec_with_events(
    cfg: RuntimeConfig,
    payload: dict[str, Any],
    progress_path: Path | None,
    timeout: float,
    request_id: str,
) -> CommandResult:
    """Issue the RPC in parallel while streaming SSE progress (file fallback)."""
    box: dict[str, Any] = {}

    def _rpc() -> None:
        try:
            box["resp"] = daemon_http_call(
                cfg,
                "/v1/rpc",
                method="POST",
                payload=payload,
                timeout=timeout,
            )
        except BaseException as exc:  # re-raised on the calling thread
            box["exc"] = exc

    rpc_thread = threading.Thread(target=_rpc, name="vcli-rpc", daemon=True)
    rpc_thread.start()

    reader = _open_sse_reader(cfg, request_id, sys.stderr)

    # Only tail the progress file when SSE is unavailable, otherwise both
    # paths would duplicate lines on stderr.
    stop_event = threading.Event()
    tail: _ProgressFileTail | None = None
    tail_thread: threading.Thread | None = None
    if reader is None and progress_path is not None:
        tail = _ProgressFileTail(progress_path, sys.stderr)
        tail_thread = threading.Thread(
            target=tail.run,
            args=(stop_event,),
            name="vcli-progress-tail",
            daemon=True,
        )
        tail_thread.start()

    try:
        rpc_thread.join(timeout=max(1.0, float(timeout) + 5.0))
        if rpc_thread.is_alive():
            raise RuntimeFailure(f"daemon RPC 超时（{timeout}s）")
    finally:
        if reader is not None:
            # Give late events (notably ``done``) a short window to arrive.
            reader.wait_done(_SSE_DRAIN_S)
            reader.stop()
            if reader.failed and progress_path is not None:
                # Mid-stream SSE failure: replay whatever the file received
                # that was not already printed by the reader.
                _drain_progress_file(progress_path, sys.stderr, skip=reader.printed_count)
        if tail is not None and tail_thread is not None:
            stop_event.set()
            tail_thread.join(timeout=2.0)
            tail.finish()
        if progress_path is not None:
            try:
                progress_path.unlink()
            except OSError:
                pass

    if "exc" in box:
        raise box["exc"]
    return _command_result_from_response(box.get("resp") or {})


def _resolve_autostart_target_cmd(
    cfg: RuntimeConfig,
    *,
    exe_path: str | None = None,
    port: int = 0,
) -> tuple[str, list[str]]:
    if exe_path:
        target = Path(exe_path).resolve()
        if not target.is_file():
            raise UsageError(f"指定的 --exe 路径不存在: {target}")
        base = [str(target)]
    elif getattr(sys, "frozen", False):
        base = [str(Path(sys.executable).resolve())]
    else:
        bundled = [
            ASSET_ROOT / "dist" / "onefile" / "vcli.exe",
            ASSET_ROOT / "dist" / "vcli_onedir" / "vcli.exe",
        ]
        hit = next((p for p in bundled if p.is_file()), None)
        base = [str(hit)] if hit is not None else [str(Path(sys.executable).resolve()), "-m", "vision_cli"]

    args = [
        *base,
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
    return subprocess.list2cmdline(args), args


def daemon_install_autostart(
    cfg: RuntimeConfig,
    *,
    task_name: str = "VisionCliDaemon",
    port: int = 0,
    exe_path: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Register (or preview) a Windows Scheduled Task running `vcli daemon run` with HIGHEST privileges at logon."""
    tname = (task_name or "").strip()
    if not tname or any(ch in tname for ch in ('"', "\r", "\n")):
        raise UsageError(f"非法计划任务名: {task_name!r}")
    tr_cmd, tr_argv = _resolve_autostart_target_cmd(cfg, exe_path=exe_path, port=port)
    schtasks_argv = [
        "schtasks.exe",
        "/Create",
        "/TN",
        tname,
        "/TR",
        tr_cmd,
        "/SC",
        "ONLOGON",
        "/RL",
        "HIGHEST",
        "/F",
    ]
    data: dict[str, Any] = {
        "task_name": tname,
        "command": tr_cmd,
        "command_argv": tr_argv,
        "schtasks_argv": schtasks_argv,
        "run_level": "HIGHEST",
        "schedule": "ONLOGON",
        "is_admin": is_admin(),
        "applied": False,
        "effect_tier": "previewed",
    }
    if not apply:
        return CommandResult(
            data=data,
            text=f"预览注册开机最高权限自启任务 [{tname}]: {subprocess.list2cmdline(schtasks_argv)}",
        )
    if os.name != "nt":
        raise UsageError("daemon install-autostart 仅支持 Windows 计划任务")
    proc = subprocess.run(schtasks_argv, capture_output=True, text=False, check=False)
    out = (proc.stdout or b"").decode("gbk", errors="replace").strip()
    err = (proc.stderr or b"").decode("gbk", errors="replace").strip()
    if proc.returncode != 0:
        msg = err or out or f"schtasks 退出码 {proc.returncode}"
        if "拒绝访问" in msg or "access is denied" in msg.lower():
            raise ElevationRequiredError(f"注册最高权限计划任务需要管理员权限: {msg}")
        raise RuntimeFailure(f"注册计划任务失败: {msg}")
    data.update({"applied": True, "effect_tier": "applied_to_system", "output": out})
    return CommandResult(
        data=data,
        text=f"已注册开机最高权限自启任务 [{tname}]: {tr_cmd}",
    )


def daemon_uninstall_autostart(
    cfg: RuntimeConfig,
    *,
    task_name: str = "VisionCliDaemon",
    apply: bool = False,
) -> CommandResult:
    """Remove (or preview removing) the Windows Scheduled Task for vcli daemon autostart."""
    tname = (task_name or "").strip()
    if not tname:
        raise UsageError("task_name 不能为空")
    schtasks_argv = ["schtasks.exe", "/Delete", "/TN", tname, "/F"]
    data: dict[str, Any] = {
        "task_name": tname,
        "schtasks_argv": schtasks_argv,
        "applied": False,
        "effect_tier": "previewed",
    }
    if not apply:
        return CommandResult(
            data=data,
            text=f"预览删除自启计划任务 [{tname}]: {subprocess.list2cmdline(schtasks_argv)}",
        )
    if os.name != "nt":
        raise UsageError("daemon uninstall-autostart 仅支持 Windows 计划任务")
    proc = subprocess.run(schtasks_argv, capture_output=True, text=False, check=False)
    out = (proc.stdout or b"").decode("gbk", errors="replace").strip()
    err = (proc.stderr or b"").decode("gbk", errors="replace").strip()
    if proc.returncode != 0:
        msg = err or out or f"schtasks 退出码 {proc.returncode}"
        if "拒绝访问" in msg or "access is denied" in msg.lower():
            raise ElevationRequiredError(f"删除计划任务需要管理员权限: {msg}")
        raise RuntimeFailure(f"删除计划任务失败: {msg}")
    data.update({"applied": True, "effect_tier": "applied_to_system", "output": out})
    return CommandResult(
        data=data,
        text=f"已卸载自启计划任务 [{tname}]",
    )


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _parse_sources(sources: str | list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not sources:
        return []
    raw_sources: Any = sources
    if isinstance(sources, str):
        try:
            raw_sources = json.loads(sources)
        except ValueError as exc:
            raise UsageError(f"--sources-json 不是合法 JSON: {exc}") from exc
    if not isinstance(raw_sources, list) or any(not isinstance(s, dict) for s in raw_sources):
        raise UsageError("sources 必须是对象数组")
    return [dict(s) for s in raw_sources]


def _resolve_collect_shm_names(
    cfg: RuntimeConfig,
    project: str,
    shm_names: list[str] | None,
    *,
    has_other_sources: bool,
) -> list[str]:
    from ..shm_bundle import discover_project_shm_names

    raw = [str(x).strip() for x in (shm_names or []) if str(x).strip()]
    resolved: list[str] = []
    seen: set[str] = set()
    want_auto = (not raw and not has_other_sources) or any(x.lower() == "auto" for x in raw)
    for item in raw:
        if item.lower() == "auto":
            continue
        if item not in seen:
            seen.add(item)
            resolved.append(item)
    if want_auto:
        for disc in discover_project_shm_names(cfg, project):
            if disc not in seen:
                seen.add(disc)
                resolved.append(disc)
    return resolved


def collect_start(
    cfg: RuntimeConfig,
    *,
    project: str,
    job_id: str | None = None,
    url: str | None = None,
    snap_comp: str | None = None,
    image_attr: str = "输出图像",
    attrs: str | None = None,
    wait: float = 0.0,
    sync_comp: str | None = None,
    status_attr: str | None = None,
    ng_values: str | None = None,
    ok_values: str | None = None,
    sample_interval: float = 2.0,
    poll_interval: float = 0.5,
    watch_dirs: list[str] | None = None,
    shm_names: list[str] | None = None,
    min_file_age: float = 0.15,
    allow_stopped: bool = False,
    max_items: int | None = None,
    max_bytes: int | None = None,
    sources: str | list[dict[str, Any]] | None = None,
    auto_daemon: bool = True,
) -> CommandResult:
    """Start a persistent Connect-Only collector inside the resident daemon."""
    parsed_sources = _parse_sources(sources)
    has_other = bool(snap_comp or watch_dirs or parsed_sources)
    eff_shm_names = _resolve_collect_shm_names(cfg, project, shm_names, has_other_sources=has_other)
    if not has_other and not eff_shm_names:
        raise UsageError("collect start 未发现工程 atomic-shm 配置；请先挂载 --mode atomic-shm 脚本，或显式提供 --shm / --comp / --watch-dir / --sources-json")
    if auto_daemon:
        start_daemon_background(cfg)
    payload: dict[str, Any] = {
        "project": project,
        "job_id": job_id,
        "url": url,
        "snap_comp": snap_comp,
        "image_attr": image_attr,
        "attrs": _split_csv(attrs),
        "wait": wait,
        "sync_comp": sync_comp,
        "status_attr": status_attr,
        "ng_values": _split_csv(ng_values),
        "ok_values": _split_csv(ok_values),
        "sample_interval_s": sample_interval,
        "poll_interval_s": poll_interval,
        "watch_dirs": list(watch_dirs or []),
        "shm_names": eff_shm_names,
        "min_file_age_s": min_file_age,
        "require_running": not allow_stopped,
        "max_items": max_items,
        "max_bytes": max_bytes,
        "sources": parsed_sources,
        "initial_cycle": True,
    }
    resp = daemon_http_call(cfg, "/v1/collect/start", method="POST", payload=payload, timeout=15.0)
    job = resp.get("job") or {}
    return CommandResult(
        data=resp,
        text=(
            f"已启动常驻采集任务 [{job.get('job_id')}]: project={project} "
            f"state={job.get('state')} cycles={job.get('cycle_count')}"
        ),
    )


def collect_stop(cfg: RuntimeConfig, *, job_id: str | None = None) -> CommandResult:
    """Stop one collector job or all running collectors cleanly."""
    resp = daemon_http_call(
        cfg,
        "/v1/collect/stop",
        method="POST",
        payload={"job_id": job_id},
        timeout=10.0,
    )
    return CommandResult(
        data=resp,
        text=f"已停止采集任务数: {resp.get('stopped_count', 0)}",
    )


def collect_status(cfg: RuntimeConfig) -> CommandResult:
    """Inspect active/stopped collector jobs inside the resident daemon."""
    live = connect_running_daemon(cfg, timeout=1.5)
    if live is None:
        return CommandResult(
            data={"daemon_running": False, "jobs": []},
            text="vision_cli daemon 未运行（无常驻采集任务）",
        )
    resp = daemon_http_call(cfg, "/v1/collect/status", method="GET", timeout=5.0)
    jobs = resp.get("jobs") or []
    lines = [
        (
            f"[{j.get('state')}] job={j.get('job_id')} cycles={j.get('cycle_count')} "
            f"skips={j.get('host_skips')} host={((j.get('last_host_check') or {}).get('reason'))} "
            f"records={((j.get('buffer') or {}).get('total_records', 0))}"
        )
        for j in jobs
    ]
    return CommandResult(
        data={"daemon_running": True, "jobs": jobs},
        text="\n".join(lines) or "(daemon 运行中，暂无采集任务)",
    )


def collect_once(
    cfg: RuntimeConfig,
    *,
    project: str,
    url: str | None = None,
    snap_comp: str | None = None,
    image_attr: str = "输出图像",
    attrs: str | None = None,
    wait: float = 0.0,
    sync_comp: str | None = None,
    status_attr: str | None = None,
    ng_values: str | None = None,
    ok_values: str | None = None,
    watch_dirs: list[str] | None = None,
    shm_names: list[str] | None = None,
    min_file_age: float = 0.0,
    allow_stopped: bool = False,
    max_items: int | None = None,
    max_bytes: int | None = None,
    sources: str | list[dict[str, Any]] | None = None,
) -> CommandResult:
    """Run one deterministic Connect-Only collection cycle locally (no background daemon needed)."""
    parsed_sources = _parse_sources(sources)
    has_other = bool(snap_comp or watch_dirs or parsed_sources)
    eff_shm_names = _resolve_collect_shm_names(cfg, project, shm_names, has_other_sources=has_other)
    if not has_other and not eff_shm_names:
        raise UsageError("collect once 未发现工程 atomic-shm 配置；请先挂载 --mode atomic-shm 脚本，或显式提供 --shm / --comp / --watch-dir / --sources-json")
    spec = CollectorConfig(
        project=project,
        url=url,
        snap_comp=snap_comp,
        image_attr=image_attr,
        attrs=_split_csv(attrs),
        wait=wait,
        sync_comp=sync_comp,
        status_attr=status_attr,
        ng_values=_split_csv(ng_values),
        ok_values=_split_csv(ok_values),
        sample_interval_s=0.0,
        poll_interval_s=0.5,
        watch_dirs=list(watch_dirs or []),
        shm_names=eff_shm_names,
        min_file_age_s=min_file_age,
        require_running=not allow_stopped,
        max_items=max_items,
        max_bytes=max_bytes,
        sources=parsed_sources,
    )
    collector = ConnectOnlyCollector(cfg, spec)
    try:
        report = collector.run_once()
    finally:
        collector.close()
    return CommandResult(
        data=report,
        text=(
            f"单次采集 [{project}]: ingested={report['ingested_count']} "
            f"host={report['host_state'].get('reason')} total={report['buffer']['total_records']}"
        ),
    )
