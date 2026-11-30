"""Unified JSON envelope, text output helpers, and safe error handling."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .errors import CliError


@dataclass(frozen=True)
class CommandResult:
    """Structured outcome returned by every CLI command handler."""

    data: Mapping[str, Any]
    text: str = ""
    returncode: int = 0
    phase: str = "ok"
    error: str | None = None
    partial: bool = False


def configure_streams() -> None:
    """Emit UTF-8 when piped/redirected so downstream JSON parsers never see mojibake."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def emit_json(payload: Mapping[str, Any]) -> None:
    print(json.dumps(dict(payload), ensure_ascii=False, indent=2, default=str))


def run_command(
    operation: str,
    as_json: bool,
    handler: Callable[[], CommandResult],
) -> int:
    """Execute one handler and emit either unified JSON or plain text."""
    try:
        result = handler()
        rc = int(result.returncode)
        if as_json:
            payload: dict[str, Any] = {
                "ok": rc == 0,
                "returncode": rc,
                "operation": operation,
                "phase": result.phase if rc != 0 else "ok",
                "data": dict(result.data),
                "error": result.error,
            }
            if result.partial:
                payload["partial"] = True
            emit_json(payload)
        else:
            if result.text:
                target = sys.stderr if rc != 0 and not result.data else sys.stdout
                print(result.text, file=target)
        return rc
    except CliError as exc:
        if as_json:
            payload = {
                "ok": False,
                "returncode": exc.returncode,
                "operation": operation,
                "phase": exc.phase,
                "data": exc.details,
                "error": str(exc),
            }
            if exc.partial:
                payload["partial"] = True
            emit_json(payload)
        else:
            print(str(exc), file=sys.stderr)
        return exc.returncode
    except OSError as exc:
        if as_json:
            emit_json({
                "ok": False,
                "returncode": 5,
                "operation": operation,
                "phase": "runtime",
                "data": {},
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 5
    except KeyboardInterrupt:
        if as_json:
            emit_json({
                "ok": False,
                "returncode": 130,
                "operation": operation,
                "phase": "cancelled",
                "data": {},
                "error": "已中断",
            })
        else:
            print("\n已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # guarantee --json never leaks an unstructured traceback
        if as_json:
            emit_json({
                "ok": False,
                "returncode": 5,
                "operation": operation,
                "phase": "internal",
                "data": {"exception_type": type(exc).__name__},
                "error": f"{type(exc).__name__}: {exc}",
            })
            return 5
        raise
