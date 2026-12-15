"""Typed exceptions that map directly to documented CLI exit codes and phases."""

from __future__ import annotations

from typing import Any, Mapping


class CliError(Exception):
    """Base error for all structured CLI failures."""

    returncode: int = 5
    phase: str = "runtime"
    default_code: str = "CLI_ERROR"

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        phase: str | None = None,
        details: Mapping[str, Any] | None = None,
        partial: bool = False,
        code: str | None = None,
        transport: str | None = None,
        source: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        if returncode is not None:
            self.returncode = int(returncode)
        if phase is not None:
            self.phase = phase
        self.details = dict(details or {})
        self.partial = bool(partial)
        self.code = code or (str(self.details.get("code")) if self.details.get("code") else self.default_code)
        self.transport = transport or (str(self.details.get("transport")) if self.details.get("transport") else None)
        self.source = source or (str(self.details.get("source")) if self.details.get("source") else None)
        if retryable is not None:
            self.retryable: bool | None = bool(retryable)
        elif "retryable" in self.details and self.details["retryable"] is not None:
            self.retryable = bool(self.details["retryable"])
        else:
            self.retryable = None


class CheckFailed(CliError):
    """Command ran cleanly, but a check or target condition is false (exit 1)."""

    returncode = 1
    phase = "check"
    default_code = "CHECK_FAILED"


class UsageError(CliError):
    """Invalid CLI arguments, path, or input format (exit 2)."""

    returncode = 2
    phase = "parse"
    default_code = "USAGE_ERROR"


class ConflictError(CliError):
    """Process holder conflict or busy host state (exit 3)."""

    returncode = 3
    phase = "conflict"
    default_code = "CONFLICT_ERROR"


class ValidationError(CliError):
    """Static XML, schema preflight, readback, or snapshot expectation failure (exit 4)."""

    returncode = 4
    phase = "validation"
    default_code = "VALIDATION_ERROR"


class RuntimeFailure(CliError):
    """External host, HTTP, filesystem, or OS runtime error (exit 5)."""

    returncode = 5
    phase = "runtime"
    default_code = "RUNTIME_FAILURE"
