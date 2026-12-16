"""Option A Windows/cross-platform Hub Runner implementing `/api/v1/runner/*` over HTTP."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import HARNESS_ROOT, RuntimeConfig
from .errors import CliError, ConflictError, RuntimeFailure, UsageError, ValidationError
from .hub_client import MAX_ATTACHMENT_BYTES, HubClient, load_runner_settings

_LOG_CHUNK_BYTES = 60 * 1024
_MAX_OUTPUT_CAPTURE_BYTES = 256 * 1024
_MAX_ARTIFACTS_PER_JOB = 100

# Heartbeat failures that mean the lease/attempt is gone for good (never retry, never
# report stale results). Transient network errors and 429/5xx are intentionally absent.
_TERMINAL_LEASE_CODES = {
    "HUB_STALE_ATTEMPT",
    "HUB_UNAUTHENTICATED",
    "HUB_PERMISSION_DENIED",
    "HUB_NOT_FOUND",
    "HUB_HTTP_401",
    "HUB_HTTP_403",
    "HUB_HTTP_404",
    "HUB_HTTP_409",
    "HUB_HTTP_410",
}
_TERMINAL_LEASE_STATUSES = {401, 403, 404, 409, 410}


def _is_terminal_lease_error(exc: CliError) -> bool:
    from .error_codes import canonical

    details = getattr(exc, "details", None) or {}
    status = details.get("http_status")
    return (canonical(getattr(exc, "code", None)) in _TERMINAL_LEASE_CODES) or (status in _TERMINAL_LEASE_STATUSES)


def _validate_rel_posix(raw_path: str, label: str) -> str:
    clean = str(raw_path or "").replace("\\", "/")
    if not clean or len(clean) > 1024 or clean.startswith("/"):
        raise ValidationError(f"{label} 必须是安全的相对路径: {raw_path!r}", code="HUB_UNSAFE_PATH")
    parts = clean.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            raise ValidationError(f"{label} 包含非法路径段: {raw_path!r}", code="HUB_UNSAFE_PATH")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in seg):
            raise ValidationError(f"{label} 包含控制字符: {raw_path!r}", code="HUB_UNSAFE_PATH")
    return clean


def _safe_extract_tar(tar_bytes: bytes, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            name = member.name.rstrip("/")
            if not name or name == ".":
                continue
            _validate_rel_posix(name, "tar member")
            if member.issym() or member.islnk():
                raise ValidationError(f"源码压缩包禁止符号/硬链接: {member.name!r}", code="HUB_UNSAFE_TAR")
            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValidationError(f"源码压缩包禁止设备节点: {member.name!r}", code="HUB_UNSAFE_TAR")
            target = (root / name).resolve()
            if target != root and root not in target.parents:
                raise ValidationError(f"源码压缩包路径越界: {member.name!r}", code="HUB_UNSAFE_TAR")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, target.open("wb") as out:
                        shutil.copyfileobj(src, out)


def _checked_artifact_path(workspace: Path, rel_path: str) -> Path:
    clean = _validate_rel_posix(rel_path, "artifact path")
    root = workspace.resolve()
    cur = root
    for seg in clean.split("/"):
        cur = cur / seg
        if cur.is_symlink():
            raise ValidationError(f"制品路径禁止符号链接: {rel_path!r}", code="HUB_UNSAFE_ARTIFACT")
    resolved = cur.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValidationError(f"制品路径越界工作目录: {rel_path!r}", code="HUB_UNSAFE_ARTIFACT")
    return resolved


def _collect_artifact_files(workspace: Path, rel_path: str) -> list[tuple[str, Path]]:
    target = _checked_artifact_path(workspace, rel_path)
    if not target.exists():
        return []
    if target.is_file():
        return [(_validate_rel_posix(rel_path, "artifact path"), target)]
    if not target.is_dir():
        return []
    collected: list[tuple[str, Path]] = []
    root = workspace.resolve()
    for p in sorted(target.rglob("*")):
        if p.is_symlink():
            raise ValidationError(f"制品目录禁止符号链接: {p}", code="HUB_UNSAFE_ARTIFACT")
        if p.is_file():
            rel = p.resolve().relative_to(root).as_posix()
            _checked_artifact_path(workspace, rel)
            collected.append((rel, p))
            if len(collected) > _MAX_ARTIFACTS_PER_JOB:
                raise ValidationError("单次任务上传制品文件数超过上限 (100)", code="HUB_TOO_MANY_ARTIFACTS")
    return collected


class _LogUploader:
    def __init__(
        self,
        client: HubClient,
        attempt_id: str,
        fencing_token: int,
        *,
        abort_event: threading.Event | None = None,
    ) -> None:
        self._client = client
        self._attempt_id = attempt_id
        self._fencing = fencing_token
        self._abort = abort_event
        self._seq = 1
        self._lock = threading.Lock()

    def write(self, stream: str, text: str) -> None:
        if self._abort is not None and self._abort.is_set():
            return
        raw = text.encode("utf-8", errors="replace")
        if not raw:
            return
        with self._lock:
            offset = 0
            while offset < len(raw):
                end = min(len(raw), offset + _LOG_CHUNK_BYTES)
                while end < len(raw) and end > offset and (raw[end] & 0xC0) == 0x80:
                    end -= 1
                if end == offset:
                    end = min(len(raw), offset + _LOG_CHUNK_BYTES)
                chunk_text = raw[offset:end].decode("utf-8", errors="replace")
                self._client.append_attempt_log(
                    self._attempt_id,
                    fencing_token=self._fencing,
                    sequence=self._seq,
                    stream=stream,
                    text=chunk_text,
                )
                self._seq += 1
                offset = end


class _HeartbeatThread:
    def __init__(
        self,
        client: HubClient,
        attempt_id: str,
        fencing_token: int,
        cancel_event: threading.Event,
        interval_seconds: float = 15.0,
        *,
        terminal_event: threading.Event | None = None,
    ) -> None:
        self._client = client
        self._attempt_id = attempt_id
        self._fencing = fencing_token
        self._cancel = cancel_event
        self._interval = max(0.05, float(interval_seconds))
        self._terminal = terminal_event if terminal_event is not None else threading.Event()
        self._terminal_error: tuple[str, str] | None = None
        self._error_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def terminal(self) -> bool:
        return self._terminal.is_set()

    @property
    def terminal_error(self) -> tuple[str, str]:
        with self._error_lock:
            return self._terminal_error or ("HUB_LEASE_LOST", "Runner 租约已失效，停止上报旧结果")

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                resp = self._client.heartbeat_attempt(self._attempt_id, fencing_token=self._fencing)
                if resp.get("cancel_requested"):
                    self._cancel.set()
            except CliError as exc:
                if _is_terminal_lease_error(exc):
                    with self._error_lock:
                        self._terminal_error = (
                            exc.code or "HUB_LEASE_LOST",
                            str(exc) or "Runner 租约已失效",
                        )
                    # Stop retrying and abort the local step; run_once reports failure
                    # instead of uploading logs/artifacts/result for a dead attempt.
                    self._terminal.set()
                    self._cancel.set()
                    return
            except Exception:
                # Transient transport/JSON errors: keep polling, the next beat may recover.
                pass

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)


def _resolve_step_argv(executable: str, args: list[str]) -> list[str]:
    clean = str(executable or "").strip()
    if clean.lower() in ("vcli", "vcli.exe"):
        if getattr(sys, "frozen", False):
            return [sys.executable, *args]
        return [sys.executable, "-m", "vision_cli", *args]
    return [clean, *args]


def _terminate_proc_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_step(
    cfg: RuntimeConfig,
    workspace: Path,
    executable: str,
    args: list[str],
    *,
    timeout_seconds: int,
    cancel_event: threading.Event,
) -> tuple[int, str, str, bool]:
    argv = _resolve_step_argv(executable, args)
    env = dict(os.environ)
    env["VISION_BIN_DIR"] = str(cfg.bin_dir)
    env["VISION_PROJECT_DIR"] = str(cfg.project_dir)
    env["VISION_STATE_DIR"] = str(cfg.state_dir)
    env.setdefault("VCLI_NO_AUTO_DAEMON", "1")
    if not getattr(sys, "frozen", False):
        existing_pp = env.get("PYTHONPATH", "")
        root_str = str(HARNESS_ROOT)
        env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str

    popen_kwargs: dict[str, Any] = {
        "cwd": str(workspace),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **popen_kwargs)
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []

    def _drain(pipe: Any, sink: list[bytes]) -> None:
        if pipe is None:
            return
        total = 0
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if total < _MAX_OUTPUT_CAPTURE_BYTES:
                    keep = chunk[: _MAX_OUTPUT_CAPTURE_BYTES - total]
                    sink.append(keep)
                    total += len(keep)
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(1, int(timeout_seconds))
    timed_out = False
    canceled = False
    while proc.poll() is None:
        if cancel_event.is_set():
            canceled = True
            _terminate_proc_tree(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _terminate_proc_tree(proc)
            break
        time.sleep(0.1)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    rc = proc.wait() if proc.poll() is None else int(proc.returncode or 0)
    out_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    err_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    if timed_out:
        raise RuntimeFailure(
            f"步骤执行超时 ({timeout_seconds}s): {executable}",
            code="PROCESS_TIMEOUT",
        )
    return rc, out_text, err_text, canceled or cancel_event.is_set()


def run_once(
    cfg: RuntimeConfig,
    client: HubClient,
    *,
    work_root: Path | None = None,
    heartbeat_seconds: float = 15.0,
    keep_workspace: bool = False,
) -> dict[str, Any]:
    """Attempt to claim and execute a single Hub Job using the `/api/v1/runner/*` protocol."""
    claimed = client.claim_job()
    if claimed is None:
        return {"claimed": False, "idle": True}

    job_id = str(claimed["id"])
    attempt_detail = claimed["attempt_detail"]
    attempt_id = str(attempt_detail["id"])
    fencing = int(attempt_detail["fencing_token"])
    pipeline = json.loads(str(claimed["pipeline_json"]))
    _validate_rel_posix(attempt_id, "attempt id")
    if "/" in attempt_id:
        raise ValidationError(f"非法 attempt id: {attempt_id!r}")

    root = (work_root or (cfg.state_dir / "hub_runner")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    workspace = root / attempt_id
    if workspace.exists():
        shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True, exist_ok=False)

    cancel_event = threading.Event()
    lease_lost_event = threading.Event()
    heartbeat: _HeartbeatThread | None = None
    logs = _LogUploader(client, attempt_id, fencing, abort_event=lease_lost_event)
    state = "succeeded"
    exit_code = 0
    error_code = ""
    error_message = ""
    uploaded_artifacts: list[dict[str, Any]] = []

    try:
        tar_bytes = client.download_attempt_source(attempt_id)
        _safe_extract_tar(tar_bytes, workspace)
        client.start_attempt(attempt_id, fencing_token=fencing)
        logs.write("system", f"vcli-hub-runner started attempt {attempt_id} (job={job_id})\n")

        heartbeat = _HeartbeatThread(
            client,
            attempt_id,
            fencing,
            cancel_event,
            interval_seconds=heartbeat_seconds,
            terminal_event=lease_lost_event,
        )

        steps = pipeline.get("steps") or []
        for idx, step in enumerate(steps, 1):
            if cancel_event.is_set():
                state = "canceled"
                break
            exe = str(step.get("executable") or "")
            args = [str(x) for x in (step.get("args") or [])]
            timeout_s = int(step.get("timeout_seconds") or 1800)
            logs.write("system", f"step {idx}: {exe} {' '.join(args)}\n")
            try:
                rc, out_txt, err_txt, was_canceled = _run_step(
                    cfg,
                    workspace,
                    exe,
                    args,
                    timeout_seconds=timeout_s,
                    cancel_event=cancel_event,
                )
            except CliError as exc:
                state = "canceled" if cancel_event.is_set() else "failed"
                error_code = exc.code or "STEP_ERROR"
                error_message = str(exc)
                logs.write("system", f"{error_message}\n")
                break
            except Exception as exc:
                state = "canceled" if cancel_event.is_set() else "failed"
                error_code = "STEP_EXEC_FAILED"
                error_message = f"step {idx} could not run: {exc}"
                logs.write("system", f"{error_message}\n")
                break

            if out_txt:
                logs.write("stdout", out_txt)
            if err_txt:
                logs.write("stderr", err_txt)
            if was_canceled:
                state = "canceled"
                break
            if rc != 0:
                state = "failed"
                error_code = "STEP_FAILED"
                error_message = f"step {idx} exited with {rc}"
                exit_code = rc
                break

        if state == "succeeded" and isinstance(pipeline.get("health_check"), dict):
            hc_obj = pipeline["health_check"]
            hc_exe = str(hc_obj.get("executable") or "").strip()
            if not hc_exe:
                state = "failed"
                error_code = "HEALTH_CHECK_FAILED"
                error_message = "health_check must declare an executable"
                logs.write("system", f"{error_message}\n")
            else:
                hc_args = [str(x) for x in (hc_obj.get("args") or [])]
                hc_timeout = int(hc_obj.get("timeout_seconds") or 300)
                logs.write("system", f"health check: {hc_exe} {' '.join(hc_args)}\n")
                try:
                    rc, out_txt, err_txt, was_canceled = _run_step(
                        cfg,
                        workspace,
                        hc_exe,
                        hc_args,
                        timeout_seconds=hc_timeout,
                        cancel_event=cancel_event,
                    )
                except CliError as exc:
                    state = "canceled" if cancel_event.is_set() else "failed"
                    if state == "failed":
                        error_code = "HEALTH_CHECK_FAILED"
                        error_message = f"health check failed: {exc}"
                    logs.write("system", f"{error_message}\n")
                except Exception as exc:
                    state = "canceled" if cancel_event.is_set() else "failed"
                    if state == "failed":
                        error_code = "HEALTH_CHECK_FAILED"
                        error_message = f"health check could not run: {exc}"
                    logs.write("system", f"{error_message}\n")
                else:
                    if out_txt:
                        logs.write("stdout", out_txt)
                    if err_txt:
                        logs.write("stderr", err_txt)
                    if was_canceled:
                        state = "canceled"
                    elif rc != 0:
                        state = "failed"
                        error_code = "HEALTH_CHECK_FAILED"
                        error_message = f"health check exited with {rc}"
                        exit_code = rc

        if state == "succeeded":
            for rel in pipeline.get("artifact_paths") or []:
                if lease_lost_event.is_set():
                    state = "failed"
                    break
                if cancel_event.is_set():
                    state = "canceled"
                    break
                for art_name, art_path in _collect_artifact_files(workspace, str(rel)):
                    if lease_lost_event.is_set():
                        state = "failed"
                        break
                    if cancel_event.is_set():
                        state = "canceled"
                        break
                    data = art_path.read_bytes()
                    if len(data) > MAX_ATTACHMENT_BYTES:
                        state = "failed"
                        error_code = "ARTIFACT_TOO_LARGE"
                        error_message = f"artifact exceeds 100 MiB: {art_name}"
                        break
                    art_meta = client.upload_attempt_artifact(
                        attempt_id,
                        fencing_token=fencing,
                        name=art_name,
                        data=data,
                    )
                    uploaded_artifacts.append(art_meta)
                if state != "succeeded":
                    break
            logs.write("system", f"uploaded {len(uploaded_artifacts)} artifact(s)\n")
    except Exception as exc:
        if state == "succeeded":
            state = "canceled" if cancel_event.is_set() else "failed"
            error_code = getattr(exc, "code", None) or "RUNNER_ERROR"
            error_message = str(exc)
    finally:
        if heartbeat is not None:
            heartbeat.stop()

    lease_lost = lease_lost_event.is_set() or (heartbeat is not None and heartbeat.terminal)
    if lease_lost:
        # The attempt was superseded or its lease expired. Never report the stale
        # run as success, and never upload old logs/artifacts/result.
        state = "failed"
        if heartbeat is not None and heartbeat.terminal:
            error_code, error_message = heartbeat.terminal_error
        elif not error_code:
            error_code = "HUB_LEASE_LOST"
            error_message = "Runner 租约已失效，停止上报旧结果"
    elif cancel_event.is_set() and state == "succeeded":
        state = "canceled"

    if not lease_lost:
        try:
            client.finish_attempt(
                attempt_id,
                fencing_token=fencing,
                state=state,
                exit_code=exit_code,
                error_code=error_code,
                error_message=error_message,
                result_json=json.dumps({"artifacts_count": len(uploaded_artifacts)}),
            )
        except CliError as exc:
            if _is_terminal_lease_error(exc):
                # The lease was reclaimed between our last heartbeat and the result
                # upload: the report was rejected, so do not pretend it succeeded.
                if state == "succeeded":
                    state = "canceled" if cancel_event.is_set() else "failed"
                error_code = error_code or exc.code or "HUB_STALE_ATTEMPT"
                error_message = error_message or str(exc)
            elif getattr(exc, "retryable", False):
                # Result delivery failed transiently; the poll loop must keep running
                # and the next claim will recover instead of replaying this attempt.
                if state == "succeeded":
                    state = "failed"
                error_code = error_code or exc.code or "HUB_UNREACHABLE"
                error_message = error_message or str(exc)
            else:
                raise

    if not keep_workspace:
        shutil.rmtree(workspace, ignore_errors=True)

    return {
        "claimed": True,
        "idle": False,
        "job_id": job_id,
        "attempt_id": attempt_id,
        "repository_id": claimed.get("repository_id"),
        "commit_oid": claimed.get("commit_oid"),
        "pipeline_path": claimed.get("pipeline_path"),
        "state": state,
        "exit_code": exit_code,
        "error_code": error_code or None,
        "error_message": error_message or None,
        "artifacts_count": len(uploaded_artifacts),
        "artifacts": uploaded_artifacts,
    }


def run_loop(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    runner_token: str | None = None,
    once: bool = False,
    poll_seconds: float = 2.0,
    heartbeat_seconds: float = 15.0,
    max_jobs: int | None = None,
    work_root: Path | None = None,
    keep_workspace: bool = False,
    stop_event: threading.Event | None = None,
    on_job_done: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run the Option A Hub Runner either for one poll (`once=True`) or continuously."""
    settings = load_runner_settings(cfg, server_override=server, token_override=runner_token)
    if not settings.server_url:
        raise UsageError("尚未配置 Hub 服务地址，请先传 --server 或运行 `hub auth` / `hub runner-register`")
    if not settings.token:
        raise UsageError("尚未配置 Runner 令牌，请运行 `hub runner-register --save --apply` 或传 --runner-token / HUB_RUNNER_TOKEN")

    client = HubClient(settings.server_url, token=settings.token, timeout=60.0)
    if once:
        res = run_once(
            cfg,
            client,
            work_root=work_root,
            heartbeat_seconds=heartbeat_seconds,
            keep_workspace=keep_workspace,
        )
        if res.get("claimed") and on_job_done is not None:
            on_job_done(res)
        return {
            "mode": "once",
            "runner": settings.public_summary(),
            **res,
        }

    executed: list[dict[str, Any]] = []
    polls = 0
    while stop_event is None or not stop_event.is_set():
        polls += 1
        try:
            res = run_once(
                cfg,
                client,
                work_root=work_root,
                heartbeat_seconds=heartbeat_seconds,
                keep_workspace=keep_workspace,
            )
        except CliError as exc:
            # A claim/transport outage must not kill the poll loop; skip this tick
            # and let the next claim recover. Non-retryable errors still surface.
            if not getattr(exc, "retryable", False):
                raise
            res = {
                "claimed": False,
                "idle": True,
                "error_code": exc.code,
                "error_message": str(exc),
            }
        if res.get("claimed"):
            executed.append(res)
            if on_job_done is not None:
                on_job_done(res)
            if max_jobs is not None and len(executed) >= max_jobs:
                break
            continue
        if max_jobs is not None and len(executed) >= max_jobs:
            break
        if stop_event is not None:
            if stop_event.wait(max(0.2, float(poll_seconds))):
                break
        else:
            time.sleep(max(0.2, float(poll_seconds)))

    return {
        "mode": "loop",
        "runner": settings.public_summary(),
        "polls": polls,
        "executed_count": len(executed),
        "executed": executed,
    }
