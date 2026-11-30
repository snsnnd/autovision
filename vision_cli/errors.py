"""Typed exceptions that map directly to documented CLI exit codes and phases."""

from __future__ import annotations

from typing import Any, Mapping


class CliError(Exception):
    """Base error for all structured CLI failures."""

    returncode: int = 5
    phase: str = "runtime"

    def __init__(
        self,
        message: str,
        *,
        returncode: int | None = None,
        phase: str | None = None,
        details: Mapping[str, Any] | None = None,
        partial: bool = False,
    ) -> None:
        super().__init__(message)
        if returncode is not None:
            self.returncode = int(returncode)
        if phase is not None:
            self.phase = phase
        self.details = dict(details or {})
        self.partial = bool(partial)


class CheckFailed(CliError):
    """Command ran cleanly, but a check or target condition is false (exit 1)."""

    returncode = 1
    phase = "check"


class UsageError(CliError):
    """Invalid CLI arguments, path, or input format (exit 2)."""

    returncode = 2
    phase = "parse"


class ConflictError(CliError):
    """Process holder conflict or busy host state (exit 3)."""

    returncode = 3
    phase = "conflict"


class ValidationError(CliError):
    """Static XML, schema preflight, readback, or snapshot expectation failure (exit 4)."""

    returncode = 4
    phase = "validation"


class RuntimeFailure(CliError):
    """External host, HTTP, filesystem, or OS runtime error (exit 5)."""

    returncode = 5
    phase = "runtime"
