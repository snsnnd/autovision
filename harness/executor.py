"""Safe shell-free CLI subprocess executor paired with ExecutionPolicy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from .gate import ExecutionPolicy


class ExecutionStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    PARSE_FAILED = "parse_failed"
    TIMEOUT = "timeout"
    BACKGROUND_UNKNOWN = "background_unknown"


@dataclass(frozen=True)
class ExecutionResult:
    argv: tuple[str, ...]
    status: ExecutionStatus
    returncode: int | None
    ok: bool
    operation: str
    phase: str
    data: Mapping[str, Any]
    error: str | None
    stdout: str
    stderr: str
    duration_ms: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv),
            "status": self.status.value,
            "returncode": self.returncode,
            "ok": self.ok,
            "operation": self.operation,
            "phase": self.phase,
            "data": dict(self.data),
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


class CliExecutor:
    """Execute ``python -m vision_cli`` commands with policy enforcement and JSON parsing."""

    def __init__(
        self,
        harness_root: str | Path,
        *,
        python_executable: str | None = None,
        policy: ExecutionPolicy | None = None,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
    ) -> None:
        self.harness_root = Path(harness_root).resolve()
        self.python_executable = python_executable or sys.executable
        self.policy = policy
        self.bin_dir = Path(bin_dir).resolve() if bin_dir else None
        self.project_dir = Path(project_dir).resolve() if project_dir else None
        self.state_dir = Path(state_dir).resolve() if state_dir else None

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_s: float = 60.0,
        background_possible: bool = False,
    ) -> ExecutionResult:
        raw_args = [str(a) for a in args]
        if self.policy is not None:
            self.policy.check_argv(raw_args)

        full_args = list(raw_args)
        if "--json" not in full_args:
            full_args.append("--json")
        if self.bin_dir and "--bin-dir" not in full_args:
            full_args.extend(["--bin-dir", str(self.bin_dir)])
        if self.project_dir and "--project-dir" not in full_args:
            full_args.extend(["--project-dir", str(self.project_dir)])
        if self.state_dir and "--state-dir" not in full_args:
            full_args.extend(["--state-dir", str(self.state_dir)])

        argv = [self.python_executable, "-m", "vision_cli", *full_args]
        started = time.monotonic()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

        proc = subprocess.Popen(
            argv,
            cwd=str(self.harness_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
        timed_out = False
        bg_unknown = False
        try:
            out_b, err_b = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            bg_unknown = bool(background_possible and proc.poll() is None)
            proc.terminate()
            try:
                out_b, err_b = proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                out_b, err_b = proc.communicate()
        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        stdout = (out_b or b"").decode("utf-8", errors="replace")
        stderr = (err_b or b"").decode("utf-8", errors="replace")

        if timed_out:
            status = ExecutionStatus.BACKGROUND_UNKNOWN if bg_unknown else ExecutionStatus.TIMEOUT
            return ExecutionResult(
                argv=tuple(argv),
                status=status,
                returncode=proc.returncode,
                ok=False,
                operation="timeout",
                phase="timeout",
                data={},
                error=f"CLI timed out after {timeout_s}s",
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
            )

        try:
            payload = json.loads(stdout.strip())
        except ValueError as exc:
            return ExecutionResult(
                argv=tuple(argv),
                status=ExecutionStatus.PARSE_FAILED,
                returncode=proc.returncode,
                ok=False,
                operation="parse_failed",
                phase="parse",
                data={},
                error=f"invalid CLI JSON output: {exc}",
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
            )

        if not isinstance(payload, dict):
            return ExecutionResult(
                argv=tuple(argv),
                status=ExecutionStatus.PARSE_FAILED,
                returncode=proc.returncode,
                ok=False,
                operation="parse_failed",
                phase="parse",
                data={},
                error="CLI JSON output is not an object",
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
            )

        rc = proc.returncode
        ok = bool(payload.get("ok") is True and rc == 0)
        return ExecutionResult(
            argv=tuple(argv),
            status=ExecutionStatus.COMPLETED if rc == 0 else ExecutionStatus.FAILED,
            returncode=rc,
            ok=ok,
            operation=str(payload.get("operation", "")),
            phase=str(payload.get("phase", "")),
            data=payload.get("data") if isinstance(payload.get("data"), dict) else {},
            error=payload.get("error"),
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
        )
