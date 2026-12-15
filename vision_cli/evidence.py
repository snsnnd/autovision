"""Lightweight failure evidence bundles under ``<state_dir>/evidence/<trace_id>/``.

Each bundle is self-contained: ``command.json`` records the invocation, ``result.json``
holds the JSON envelope that was (or will be) emitted, and ``error.txt`` keeps the
human-readable failure.  Writes are atomic and a repeated ``trace_id`` never
silently overwrites an existing bundle.

Evidence capture is best effort: callers must treat any failure here as non-fatal
so a command failure is never turned into a crash.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

# Failures in these phases carry the most diagnostic value for writes/runtime.
CAPTURE_PHASES = frozenset({"runtime", "validation", "conflict"})

_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\s]+')


def new_trace_id() -> str:
    """Return a short, filename-safe evidence/flow trace identifier."""
    return f"tr_{uuid.uuid4().hex[:12]}"


def evidence_root(cfg: Any) -> Path:
    """Resolve the evidence root without assuming a concrete config class."""
    explicit = getattr(cfg, "evidence_dir", None)
    if explicit:
        return Path(explicit).resolve()
    state_dir = getattr(cfg, "state_dir", None)
    if state_dir:
        return (Path(state_dir) / "evidence").resolve()
    raise ValueError("无法解析 evidence 目录: cfg 缺少 evidence_dir/state_dir")


def _safe_name(raw: str) -> str:
    cleaned = _UNSAFE_NAME.sub("_", str(raw)).strip("._")
    return cleaned[:120]


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a same-directory temp file and atomic replace."""
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _create_unique_dir(root: Path, trace_id: str) -> Path:
    """Create ``root/<trace_id>`` (or a ``-N`` suffix) so bundles never overwrite."""
    base = _safe_name(trace_id) or new_trace_id()
    candidate = root / base
    suffix = 1
    while True:
        try:
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        except FileExistsError:
            suffix += 1
            candidate = root / f"{base}-{suffix}"


def _as_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def write_evidence(
    cfg: Any,
    *,
    trace_id: str,
    operation: str,
    argv: list[str] | tuple[str, ...] | None,
    result: Mapping[str, Any] | Any,
    error: str | None,
    extra: Mapping[str, Any] | None = None,
) -> Path:
    """Persist one evidence bundle and return its directory.

    ``extra`` maps file names to ``str``/``bytes``/JSON-serializable values.
    """
    root = evidence_root(cfg)
    root.mkdir(parents=True, exist_ok=True)
    target = _create_unique_dir(root, str(trace_id))

    command = {
        "trace_id": str(trace_id),
        "operation": str(operation),
        "argv": [str(item) for item in (argv or [])],
        "cwd": str(Path.cwd()),
        "captured_at": datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write(target / "command.json", _as_bytes(command))
    _atomic_write(target / "result.json", _as_bytes(result))
    if error:
        _atomic_write(target / "error.txt", _as_bytes(str(error)))
    for name, value in (extra or {}).items():
        safe = _safe_name(str(name))
        if not safe:
            continue
        _atomic_write(target / safe, _as_bytes(value))
    return target


def _is_mutating(operation: str) -> bool:
    try:
        from .command_registry import get_command_spec

        return bool(get_command_spec(operation).mutating)
    except Exception:
        return False


def should_capture_failure(operation: str, phase: str, code: str | None = None) -> bool:
    """Decide whether an automatic evidence bundle is warranted.

    Plain ``UsageError``/parse failures are deliberately excluded unless
    ``VCLI_EVIDENCE=1`` is set.  Runtime/validation/conflict failures always
    qualify, and any failure of a mutating command is retained.
    """
    if os.environ.get("VCLI_EVIDENCE") == "1":
        return True
    if phase in ("parse", "cancelled"):
        return False
    if phase in CAPTURE_PHASES:
        return True
    return _is_mutating(operation)


def write_failure_evidence(
    cfg: Any,
    *,
    operation: str,
    argv: list[str] | tuple[str, ...] | None,
    payload: Mapping[str, Any],
    error: str | None,
    phase: str,
    code: str | None = None,
) -> Path | None:
    """Best-effort wrapper used by the command envelope; never raises."""
    try:
        if not should_capture_failure(operation, phase, code):
            return None
        details = payload.get("data")
        used_trace = ""
        if isinstance(details, Mapping):
            used_trace = str(details.get("trace_id") or "")
        return write_evidence(
            cfg,
            trace_id=used_trace or new_trace_id(),
            operation=operation,
            argv=argv,
            result=payload,
            error=error,
        )
    except Exception:
        return None
