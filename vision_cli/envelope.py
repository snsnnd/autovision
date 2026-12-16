"""Unified JSON envelope, text output helpers, and safe error handling."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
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


def read_stdin_text(label: str = "输入") -> str:
    """Read UTF-8 text from sys.stdin cleanly for PowerShell-safe pipe workflows."""
    from .errors import UsageError

    raw = sys.stdin.read()
    if not raw or not raw.strip():
        raise UsageError(f"从标准输入 (-) 读取的{label}为空")
    return raw


def _prune_empty(value: Any) -> Any:
    """Recursively drop null, empty string, empty list, and empty dict fields from ``data``."""
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            pv = _prune_empty(v)
            if pv is None or pv == "" or pv == [] or pv == {}:
                continue
            cleaned[str(k)] = pv
        return cleaned
    if isinstance(value, list):
        out = []
        for item in value:
            pi = _prune_empty(item)
            if pi is None or pi == "" or pi == [] or pi == {}:
                continue
            out.append(pi)
        return out
    return value


def _field_paths(fields: str | tuple[str, ...] | list[str] | None) -> list[str] | None:
    """Normalize ``--fields`` input into ordered dot paths (``None`` = no projection)."""
    if fields is None:
        return None
    if isinstance(fields, str):
        raw = fields.split(",")
    else:
        raw = list(fields)
    paths = [str(item).strip() for item in raw if str(item).strip()]
    return paths or None


_MISSING = object()


def _parse_path_part(part: str) -> list[tuple[Any, ...]]:
    """Split one dot segment into key/index/wildcard tokens.

    ``items[0]`` -> key ``items`` + index ``0``; ``projects[*]`` -> key + wildcard;
    ``-1`` -> index ``-1``. Malformed brackets are treated as a literal key.
    """
    base = part
    suffixes: list[tuple[Any, ...]] = []
    saw_bracket = False
    while base.endswith("]"):
        open_at = base.rfind("[")
        if open_at < 0:
            break
        inner = base[open_at + 1 : -1]
        base = base[:open_at]
        saw_bracket = True
        if inner == "*":
            suffixes.append(("wild",))
        else:
            try:
                suffixes.append(("index", int(inner)))
            except ValueError:
                return [("key", part)]
    if not saw_bracket:
        try:
            return [("index", int(part))]
        except ValueError:
            return [("wild",)] if part == "*" else [("key", part)]
    tokens: list[tuple[Any, ...]] = []
    if base:
        tokens.append(("key", base))
    tokens.extend(reversed(suffixes))
    return tokens


def _parse_path_tokens(path: str) -> list[tuple[Any, ...]]:
    tokens: list[tuple[Any, ...]] = []
    for part in path.split("."):
        if part:
            tokens.extend(_parse_path_part(part))
    return tokens


def _resolve_index(cursor: Any, index: int) -> Any:
    """Return the actual access key for a numeric index, or ``_MISSING``."""
    if isinstance(cursor, Mapping):
        raw = str(index)
        return raw if raw in cursor else _MISSING
    if isinstance(cursor, list):
        actual = index if index >= 0 else len(cursor) + index
        if 0 <= actual < len(cursor):
            return actual
    return _MISSING


def _merge_trees(left: Any, right: Any) -> Any:
    """Deep-merge projection trees; right-hand values win on scalar conflicts."""
    if left is _MISSING:
        return right
    if right is _MISSING:
        return left
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        merged = dict(left)
        for key, value in right.items():
            merged[key] = _merge_trees(merged[key], value) if key in merged else value
        return merged
    return right


def _finalize_projection(node: Any) -> Any:
    if isinstance(node, dict):
        if node and all(isinstance(key, int) for key in node):
            return [_finalize_projection(node[key]) for key in sorted(node)]
        return {str(key): _finalize_projection(value) for key, value in node.items()}
    return node


def _unique_remainders(remainders: list[list[tuple[Any, ...]]]) -> list[list[tuple[Any, ...]]]:
    seen: set[tuple[tuple[Any, ...], ...]] = set()
    unique: list[list[tuple[Any, ...]]] = []
    for remainder in remainders:
        marker = tuple(remainder)
        if marker not in seen:
            seen.add(marker)
            unique.append(remainder)
    return unique


def _wildcard_element(merged: Any, remainders: list[list[tuple[Any, ...]]]) -> Any:
    """Project one list element selected by ``[*]``.

    A single trailing field/index selection unwraps to its value so
    ``projects[*].name`` yields a flat scalar list. Multiple selections merge
    into one mapping per index, and longer paths keep their structure.
    """
    if (
        len(remainders) == 1
        and len(remainders[0]) == 1
        and isinstance(merged, Mapping)
        and len(merged) == 1
    ):
        return next(iter(merged.values()))
    return _finalize_projection(merged)


def _project_paths(cursor: Any, token_paths: list[list[tuple[Any, ...]]]) -> Any:
    """Resolve a group of parsed paths against ``cursor`` into a projection tree."""
    non_empty = [tokens for tokens in token_paths if tokens]
    if not non_empty:
        # Whole-node selection (e.g. ``projects`` or ``projects[*]``).
        return cursor
    # Deeper selections win over whole-node selections, matching legacy behavior.
    token_paths = non_empty

    result: dict[Any, Any] = {}
    key_groups: dict[str, list[list[tuple[Any, ...]]]] = {}
    index_groups: dict[Any, list[list[tuple[Any, ...]]]] = {}
    wild_remainders: list[list[tuple[Any, ...]]] = []

    for tokens in token_paths:
        head = tokens[0]
        kind = head[0]
        if kind == "wild":
            wild_remainders.append(tokens[1:])
        elif kind == "index":
            access = _resolve_index(cursor, head[1])
            if access is _MISSING:
                continue
            index_groups.setdefault(access, []).append(tokens[1:])
        else:
            key = head[1]
            if isinstance(cursor, Mapping) and key in cursor:
                key_groups.setdefault(key, []).append(tokens[1:])

    for key, subs in key_groups.items():
        child = _project_paths(cursor[key], subs)
        if child is not _MISSING:
            result[key] = _merge_trees(result.get(key, _MISSING), child)

    for access, subs in index_groups.items():
        child = _project_paths(cursor[access], subs)
        if child is _MISSING:
            continue
        out_key = int(access) if isinstance(access, str) and access.isdigit() else access
        result[out_key] = _merge_trees(result.get(out_key, _MISSING), child)

    if wild_remainders and isinstance(cursor, list):
        remainders = _unique_remainders(wild_remainders)
        entries: dict[int, Any] = {}
        for index, item in enumerate(cursor):
            merged: Any = _MISSING
            for remainder in remainders:
                child = _project_paths(item, [remainder])
                if child is not _MISSING:
                    merged = _merge_trees(merged, child)
            if merged is not _MISSING:
                entries[index] = _wildcard_element(merged, remainders)
        if entries:
            result = _merge_trees(result, entries)

    return result if result else _MISSING


def _project_data(data: Mapping[str, Any], paths: list[str]) -> dict[str, Any]:
    """Select requested dot paths from ``data``.

    Numeric segments index lists and keep the legacy compressed list shape
    (``projects.0.name`` / ``projects.-1.name`` -> ``{"projects": [{"name": ...}]}``),
    while ``[*]`` maps over every element and returns a flat scalar list or the
    whole items. Multiple wildcard paths merge per index. Missing paths,
    out-of-range indices, and wildcards over non-lists are omitted.
    """
    token_paths = [
        tokens for tokens in (_parse_path_tokens(path) for path in paths) if tokens
    ]
    if not token_paths:
        return {}
    projected = _project_paths(data, token_paths)
    if projected is _MISSING:
        return {}
    finalized = _finalize_projection(projected)
    return finalized if isinstance(finalized, dict) else {"value": finalized}


def emit_json(
    payload: Mapping[str, Any],
    *,
    compact: bool = False,
    fields: str | tuple[str, ...] | list[str] | None = None,
) -> int:
    out = dict(payload)
    paths = _field_paths(fields)
    if paths is not None and isinstance(out.get("data"), Mapping):
        out["data"] = _project_data(out["data"], paths)
    if compact:
        if "data" in out and isinstance(out["data"], Mapping):
            out["data"] = _prune_empty(out["data"])
        rendered = json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        rendered = json.dumps(out, ensure_ascii=False, indent=2, default=str)
    print(rendered)
    return len(rendered.encode("utf-8"))


def _attach_evidence(
    payload: dict[str, Any],
    *,
    evidence_cfg: Any,
    operation: str,
    argv: list[str] | None,
    error_text: str | None,
    phase: str,
) -> Path | None:
    """Write a best-effort failure bundle and expose its path in the envelope.

    Any failure here is swallowed: evidence must never turn a command failure
    into a crash or change a successful result.
    """
    if evidence_cfg is None:
        return None
    try:
        from . import evidence as _evidence

        path = _evidence.write_failure_evidence(
            evidence_cfg,
            operation=operation,
            argv=argv,
            payload=payload,
            error=error_text,
            phase=phase,
            code=payload.get("code"),
        )
    except Exception:
        return None
    if path is None:
        return None
    try:
        data = payload.get("data")
        if isinstance(data, Mapping):
            merged = dict(data)
            merged["evidence_dir"] = str(path)
            payload["data"] = merged
        else:
            payload["data"] = {"evidence_dir": str(path)}
        payload["evidence_dir"] = str(path)
    except Exception:
        return None
    return path


_MUTATING_CACHE: dict[str, bool | None] = {}


def _mutating_of(operation: str) -> bool | None:
    """Static registry lookup; ``None`` when the operation is unknown."""
    if operation in _MUTATING_CACHE:
        return _MUTATING_CACHE[operation]
    if operation == "cli.parse":
        _MUTATING_CACHE[operation] = False  # nothing ran, so nothing was written
        return False
    try:
        from .command_registry import COMMAND_REGISTRY

        spec = COMMAND_REGISTRY.get(operation)
        value: bool | None = None if spec is None else spec.mutating
    except Exception:
        value = None
    _MUTATING_CACHE[operation] = value
    return value


def attach_write_state(
    payload: dict[str, Any],
    *,
    operation: str,
    data: Mapping[str, Any],
    returncode: int,
    error_type: str | None = None,
    argv: list[str] | None = None,
) -> None:
    """Add the five-state ``write_state``; never overwrites an explicit value."""
    from .write_semantics import (
        MISMATCH,
        UNCHANGED,
        UNKNOWN,
        derive_write_state,
        scope_states_from_tier,
    )

    state = derive_write_state(
        returncode=returncode,
        data=data,
        mutating=_mutating_of(operation),
        error_type=error_type,
        partial=bool(payload.get("partial")),
    )
    if state and "write_state" not in payload:
        payload["write_state"] = state

    target = payload.get("data")
    # Derive scopes for every mutating command; explicit values always win.
    if isinstance(target, dict) and "scope_states" not in target:
        scopes = scope_states_from_tier(target.get("effect_tier"))
        if scopes:
            if state in (MISMATCH, UNKNOWN):
                scopes = dict.fromkeys(scopes, state)
            target["scope_states"] = scopes

    # A preview is one flag short of doing the work: hand agents the command
    # they need instead of making them reconstruct it.
    if (
        argv
        and state == UNCHANGED
        and isinstance(target, dict)
        and target.get("effect_tier") == "previewed"
        and "--apply" not in argv
        and "next" not in payload
    ):
        payload["next"] = {"argv": [*argv, "--apply"], "reason": "apply_preview"}


def attach_error_meta(
    payload: dict[str, Any],
    *,
    code: object,
    retryable: bool | None = None,
) -> None:
    """Canonicalise ``code`` and add ``owner``/``retryable`` to a failure receipt.

    Unknown codes collapse to ``INTERNAL_ERROR`` with the raw value preserved in
    ``unknown_code``. An explicit ``retryable`` (e.g. HTTP 429/5xx) wins over the
    table default.
    """
    from .error_codes import describe

    name, entry, unknown = describe(code)
    payload["code"] = name
    if unknown is not None:
        payload["unknown_code"] = unknown
    payload["owner"] = entry.owner
    payload["retryable"] = entry.retryable if retryable is None else bool(retryable)


def run_command(
    operation: str,
    as_json: bool,
    handler: Callable[[], CommandResult],
    *,
    compact_json: bool = False,
    quiet: bool = False,
    fields: str | tuple[str, ...] | list[str] | None = None,
    rethrow: tuple[type[BaseException], ...] = (),
    on_complete: Callable[[int, str, Mapping[str, Any], str | None, float, int], None] | None = None,
    evidence_cfg: Any | None = None,
    argv: list[str] | None = None,
) -> int:
    """Execute one handler and emit either unified JSON or plain text.

    ``quiet`` suppresses successful stdout only; failures are always emitted.
    ``fields`` selects ``data`` dot paths (and implies JSON at the caller).
    ``evidence_cfg``/``argv`` are optional; when supplied, failures of
    mutating/runtime/validation/conflict commands write an evidence bundle.
    """
    t0 = time.monotonic()
    rec_rc = 0
    rec_phase = "ok"
    rec_data: Mapping[str, Any] = {}
    rec_err: str | None = None
    out_bytes = 0
    try:
        result = handler()
        rc = int(result.returncode)
        rec_rc = rc
        rec_phase = result.phase if rc != 0 else "ok"
        rec_data = dict(result.data)
        rec_err = result.error
        payload: dict[str, Any] | None = None
        if rc != 0:
            payload = {
                "ok": False,
                "returncode": rc,
                "operation": operation,
                "phase": rec_phase,
                "data": dict(rec_data),
                "error": result.error,
            }
            if result.partial:
                payload["partial"] = True
            if _attach_evidence(
                payload,
                evidence_cfg=evidence_cfg,
                operation=operation,
                argv=argv,
                error_text=result.error,
                phase=rec_phase,
            ) is not None:
                rec_data = payload["data"]
            attach_write_state(
                payload, operation=operation, data=rec_data, returncode=rc,
                argv=list(argv or []),
            )
        if rc == 0 and quiet:
            # Successful output is intentionally silent; the exit code is unchanged.
            pass
        elif as_json:
            if payload is None:
                payload = {
                    "ok": True,
                    "returncode": rc,
                    "operation": operation,
                    "phase": rec_phase,
                    "data": rec_data,
                    "error": result.error,
                }
                if result.partial:
                    payload["partial"] = True
                attach_write_state(
                    payload, operation=operation, data=rec_data, returncode=rc,
                    argv=list(argv or []),
                )
            out_bytes = emit_json(payload, compact=compact_json, fields=fields)
        else:
            if result.text:
                target = (
                    sys.stderr
                    if rc != 0 and (quiet or not result.data)
                    else sys.stdout
                )
                print(result.text, file=target)
                out_bytes = len(result.text.encode("utf-8"))
        return rc
    except CliError as exc:
        if rethrow and isinstance(exc, rethrow):
            raise
        rec_rc = exc.returncode
        rec_phase = exc.phase
        rec_data = exc.details
        rec_err = str(exc)
        payload = {
            "ok": False,
            "returncode": exc.returncode,
            "operation": operation,
            "phase": exc.phase,
            "code": getattr(exc, "code", "CLI_ERROR"),
            "data": exc.details,
            "error": str(exc),
        }
        if getattr(exc, "transport", None):
            payload["transport"] = exc.transport
        if getattr(exc, "source", None):
            payload["source"] = exc.source
        attach_error_meta(
            payload,
            code=payload.get("code"),
            retryable=getattr(exc, "retryable", None),
        )
        if exc.partial:
            payload["partial"] = True
        attach_write_state(
            payload,
            operation=operation,
            data=exc.details,
            returncode=exc.returncode,
            error_type=type(exc).__name__,
            argv=list(argv or []),
        )
        if _attach_evidence(
            payload,
            evidence_cfg=evidence_cfg,
            operation=operation,
            argv=argv,
            error_text=str(exc),
            phase=exc.phase,
        ) is not None:
            rec_data = payload["data"]
            try:
                exc.details["evidence_dir"] = payload["evidence_dir"]
            except Exception:
                pass
        if as_json:
            out_bytes = emit_json(payload, compact=compact_json, fields=fields)
        else:
            print(str(exc), file=sys.stderr)
            out_bytes = len(str(exc).encode("utf-8"))
        return exc.returncode
    except OSError as exc:
        rec_rc = 5
        rec_phase = "runtime"
        rec_err = f"{type(exc).__name__}: {exc}"
        payload = {
            "ok": False,
            "returncode": 5,
            "operation": operation,
            "phase": "runtime",
            "data": {},
            "error": rec_err,
        }
        if _attach_evidence(
            payload,
            evidence_cfg=evidence_cfg,
            operation=operation,
            argv=argv,
            error_text=rec_err,
            phase=rec_phase,
        ) is not None:
            rec_data = payload["data"]
        if as_json:
            out_bytes = emit_json(payload, compact=compact_json, fields=fields)
        else:
            print(rec_err, file=sys.stderr)
            out_bytes = len(rec_err.encode("utf-8"))
        return 5
    except KeyboardInterrupt:
        rec_rc = 130
        rec_phase = "cancelled"
        rec_err = "已中断"
        if as_json:
            out_bytes = emit_json({
                "ok": False,
                "returncode": 130,
                "operation": operation,
                "phase": "cancelled",
                "data": {},
                "error": "已中断",
            }, compact=compact_json, fields=fields)
        else:
            print("\n已中断", file=sys.stderr)
            out_bytes = len("已中断".encode("utf-8"))
        return 130
    except Exception as exc:  # guarantee --json never leaks an unstructured traceback
        rec_rc = 5
        rec_phase = "internal"
        rec_data = {"exception_type": type(exc).__name__}
        rec_err = f"{type(exc).__name__}: {exc}"
        payload = {
            "ok": False,
            "returncode": 5,
            "operation": operation,
            "phase": "internal",
            "data": dict(rec_data),
            "error": rec_err,
        }
        if _attach_evidence(
            payload,
            evidence_cfg=evidence_cfg,
            operation=operation,
            argv=argv,
            error_text=rec_err,
            phase=rec_phase,
        ) is not None:
            rec_data = payload["data"]
        if as_json:
            out_bytes = emit_json(payload, compact=compact_json, fields=fields)
            return 5
        raise
    finally:
        if on_complete is not None:
            try:
                on_complete(
                    rec_rc,
                    rec_phase,
                    rec_data,
                    rec_err,
                    round((time.monotonic() - t0) * 1000.0, 2),
                    out_bytes,
                )
            except Exception:
                pass
