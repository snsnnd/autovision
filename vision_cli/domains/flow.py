"""Arbitrary user-composable CLI workflow runner and macro store (`flow`)."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import math
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .. import flow_run_store as run_store
from .. import progress_channel
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import CliError, UsageError, ValidationError
from ..runtime_route import normalize_route, use_route

_VALID_FLOW_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_EXPR_FULL_RE = re.compile(r"^\$\{([^}]+)\}$")
_EXPR_PART_RE = re.compile(r"\$\{([^}]+)\}")
_DISALLOWED_STEP_OPS = frozenset({
    "flow.run",
    "daemon.run",
    "daemon.start",
    "daemon.stop",
    "daemon.exec",
})
_GLOBAL_STRIP_WITH_VALUE = ("--bin-dir", "--project-dir", "--state-dir")
_GLOBAL_STRIP_FLAGS = frozenset({"--json", "--min-json", "--via-daemon", "--local"})

# Optional, composable read-only gate primitive. Operators are intentionally a
# small closed set; ``all``/``any``/``not`` may nest. Gates never mutate state.
_GATE_OPS = frozenset({"==", "!=", ">", ">=", "<", "<=", "contains", "exists", "not_exists"})
_GATE_NO_VALUE_OPS = frozenset({"exists", "not_exists"})
_GATE_ON_FAIL = frozenset({"stop", "continue"})


def _validate_gate_condition(cond: Any, path: str, *, depth: int = 0) -> None:
    """Validate one gate condition tree without evaluating any runtime value."""
    if depth > 16:
        raise ValidationError(f"`{path}` gate 条件嵌套超过 16 层")
    if not isinstance(cond, dict):
        raise ValidationError(f"`{path}` 必须是 JSON 对象")
    logical = [key for key in ("all", "any") if key in cond]
    if "not" in cond:
        if logical or any(key in cond for key in ("from", "op", "value")):
            raise ValidationError(f"`{path}.not` 不能与 `all`/`any`/`from`/`op`/`value` 混用")
        _validate_gate_condition(cond["not"], f"{path}.not", depth=depth + 1)
        return
    if logical:
        if len(logical) > 1:
            raise ValidationError(f"`{path}` 不能同时声明 `all` 与 `any`")
        key = logical[0]
        items = cond[key]
        if not isinstance(items, list) or not items:
            raise ValidationError(f"`{path}.{key}` 必须是非空条件数组")
        for idx, child in enumerate(items):
            _validate_gate_condition(child, f"{path}.{key}[{idx}]", depth=depth + 1)
        return
    if "from" not in cond:
        raise ValidationError(f"`{path}` 条件必须提供 `from`，或使用 `all`/`any`/`not`")
    op = cond.get("op")
    if op not in _GATE_OPS:
        raise ValidationError(
            f"`{path}.op` 不支持 {op!r}（支持: {', '.join(sorted(_GATE_OPS))}）"
        )
    if op not in _GATE_NO_VALUE_OPS and "value" not in cond:
        raise ValidationError(f"`{path}.value` 在 op={op} 时必填")


class _FlowCancelled(Exception):
    """Internal cooperative-cancellation signal raised at a safe step boundary."""

    def __init__(self, step_id: str, where: str) -> None:
        super().__init__(where)
        self.step_id = step_id
        self.where = where


def _control_checkpoint(step_id: str, where: str) -> None:
    """Raise :class:`_FlowCancelled` when the daemon/job control asks to stop.

    This is a no-op in local CLI execution (no control context registered).
    """
    try:
        if progress_channel.checkpoint(where=where):
            raise _FlowCancelled(step_id, where)
    except _FlowCancelled:
        raise
    except Exception:  # pragma: no cover - control telemetry is best effort
        return


_CANCEL_POLL_INTERVAL_S = 0.25


@contextlib.contextmanager
def _ignore_external_cancel(ctx: dict[str, Any]) -> Any:
    """Run cleanup even when the durable run record was marked cancelled."""
    previous = ctx.get("_flow_ignore_cancel", False)
    ctx["_flow_ignore_cancel"] = True
    try:
        yield
    finally:
        ctx["_flow_ignore_cancel"] = previous


def _external_cancel_requested(ctx: dict[str, Any]) -> bool:
    """Return True when the durable run record was marked cancelled elsewhere.

    ``flow cancel`` from another client only flips the persisted status. A
    running flow polls it (throttled) at safe boundaries so cooperative cancel
    works without killing the process. Local runs without a record never match.
    """
    if ctx.get("_flow_ignore_cancel"):
        return False
    run_id = ctx.get("_flow_run_id")
    cfg = ctx.get("_flow_cfg")
    if not run_id or cfg is None:
        return False
    now = time.monotonic()
    last = ctx.get("_flow_cancel_checked_at")
    if isinstance(last, (int, float)) and now - float(last) < _CANCEL_POLL_INTERVAL_S:
        return False
    ctx["_flow_cancel_checked_at"] = now
    # The marker is the authoritative cancel request; the record status is a
    # fallback for runs cancelled by older code paths.
    if run_store.is_cancel_requested(cfg, str(run_id)):
        return True
    try:
        record = run_store.read_run(cfg, str(run_id))
    except Exception:  # pragma: no cover - never turn a read failure into cancel
        return False
    return str(record.get("status") or "") == run_store.STATUS_CANCELLED


def flows_dir(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "flows"


def _normalize_flow_name(name: str) -> str:
    raw = (name or "").strip()
    if raw.lower().endswith(".json"):
        raw = raw[:-5]
    if not raw or raw in (".", "..") or not _VALID_FLOW_NAME.fullmatch(raw):
        raise UsageError(f"非法 flow 名称 {name!r}（仅允许字母/数字/._- 的单层名称）")
    return raw


def _flow_path(cfg: RuntimeConfig, name: str) -> Path:
    norm = _normalize_flow_name(name)
    return flows_dir(cfg) / f"{norm}.json"


def _parse_var_overrides(raw_vars: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw_vars or ():
        if "=" not in item:
            raise UsageError(f"--var 参数必须是 KEY=VALUE 格式: {item!r}")
        k, v = item.split("=", 1)
        key = k.strip()
        if not key:
            raise UsageError(f"--var 变量名不能为空: {item!r}")
        out[key] = v
    return out


def _load_spec(
    cfg: RuntimeConfig,
    *,
    spec_file: str | None = None,
    spec_json: str | None = None,
    name: str | None = None,
) -> tuple[dict[str, Any], str]:
    sources = [bool(spec_file), bool(spec_json), bool(name)]
    if sum(sources) != 1:
        raise UsageError("请从 `--spec <path|->`、`--spec-json <json|->` 或 `--name <macro>` 中恰好指定一种来源")

    source_label = ""
    raw_text = ""
    if spec_file is not None:
        if spec_file.strip() == "-":
            from ..envelope import read_stdin_text

            raw_text = read_stdin_text("flow spec JSON")
            source_label = "<stdin>"
        else:
            p = Path(spec_file)
            if not p.is_file():
                raise UsageError(f"flow 配置文件不存在: {p}")
            try:
                raw_text = p.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise UsageError(f"读取 flow 配置文件失败: {exc}") from exc
            source_label = str(p)
    elif spec_json is not None:
        if spec_json.strip() == "-":
            from ..envelope import read_stdin_text

            raw_text = read_stdin_text("flow spec JSON")
            source_label = "<stdin>"
        else:
            raw_text = spec_json
            source_label = "<inline>"
    else:
        p = _flow_path(cfg, str(name))
        if not p.is_file():
            raise UsageError(f"未找到已保存的 flow 宏 '{name}': {p}")
        try:
            raw_text = p.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise UsageError(f"读取已保存的 flow 宏失败: {exc}") from exc
        source_label = f"macro:{p.stem}"

    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise UsageError(f"flow JSON 解析失败 ({source_label}): {exc}") from exc
    if not isinstance(parsed, dict):
        raise UsageError("flow 规格必须是 JSON 对象")
    return parsed, source_label


def _validate_step_list(
    items: list[Any],
    block_name: str,
    seen_ids: set[str],
    *,
    allow_compensate: bool = False,
    in_compensation: bool = False,
) -> None:
    for idx, step in enumerate(items):
        if not isinstance(step, dict):
            raise ValidationError(f"`{block_name}[{idx}]` 必须是 JSON 对象")
        has_args = "args" in step and step["args"] is not None
        has_sleep = step.get("sleep_ms") is not None
        has_assert = step.get("assert") is not None
        has_gate = step.get("gate") is not None
        has_loop = any(step.get(k) is not None for k in ("foreach", "repeat", "while"))

        if has_gate:
            if has_args or has_sleep or has_assert or has_loop or step.get("steps") is not None:
                raise ValidationError(
                    f"`{block_name}[{idx}].gate` 只能作为独立只读步骤，不能与 `args`/`sleep_ms`/`assert`/循环/`steps` 混用"
                )
            _validate_gate_condition(step["gate"], f"`{block_name}[{idx}].gate")
            on_fail = step.get("on_fail")
            if on_fail is not None and str(on_fail).strip().lower() not in _GATE_ON_FAIL:
                raise ValidationError(
                    f"`{block_name}[{idx}].on_fail` 必须是 stop 或 continue"
                )
            if step.get("failure") is not None and not isinstance(step["failure"], str):
                raise ValidationError(f"`{block_name}[{idx}].failure` 必须是字符串")

        if has_args:
            args = step.get("args")
            if not isinstance(args, list) or not args or not all(isinstance(x, (str, int, float, bool)) for x in args):
                raise ValidationError(f"`{block_name}[{idx}].args` 必须是非空参数数组")
        elif has_loop:
            if not isinstance(step.get("steps"), list) or not step["steps"]:
                raise ValidationError(f"`{block_name}[{idx}]` 循环步骤必须提供非空 `steps` 数组或 `args`")
        elif not has_sleep and not has_assert and not has_gate:
            raise ValidationError(
                f"`{block_name}[{idx}]` 必须提供 `args`、`sleep_ms`、`assert`、`gate` 或循环指令之一"
            )

        if step.get("steps") is not None:
            if not isinstance(step["steps"], list) or not step["steps"]:
                raise ValidationError(f"`{block_name}[{idx}].steps` 必须是非空数组")
            _validate_step_list(
                step["steps"],
                f"{block_name}[{idx}].steps",
                seen_ids,
                allow_compensate=False,
                in_compensation=in_compensation,
            )

        raw_compensate = step.get("compensate")
        if raw_compensate is not None:
            if in_compensation:
                raise ValidationError(
                    f"`{block_name}[{idx}]` 是补偿步骤，禁止再声明 `compensate`（不支持递归补偿）"
                )
            if not allow_compensate:
                raise ValidationError(
                    f"`{block_name}[{idx}].compensate` 仅允许声明在顶层 `steps` 步骤上"
                )
            if not isinstance(raw_compensate, list) or not raw_compensate:
                raise ValidationError(f"`{block_name}[{idx}].compensate` 必须是非空步骤数组")
            _validate_step_list(
                raw_compensate,
                f"{block_name}[{idx}].compensate",
                seen_ids,
                allow_compensate=False,
                in_compensation=True,
            )

        if step.get("max_iterations") is not None:
            mx = step["max_iterations"]
            if isinstance(mx, bool) or not isinstance(mx, int) or mx <= 0:
                raise ValidationError(f"`{block_name}[{idx}].max_iterations` 必须是正整数")
        if step.get("repeat") is not None:
            rep = step["repeat"]
            if isinstance(rep, bool) or not isinstance(rep, int) or rep <= 0:
                raise ValidationError(f"`{block_name}[{idx}].repeat` 必须是正整数")
        if step.get("as") is not None and not str(step["as"]).strip():
            raise ValidationError(f"`{block_name}[{idx}].as` 不能为空白")

        if has_assert:
            raw_asrt = step["assert"]
            if not (isinstance(raw_asrt, str) or (isinstance(raw_asrt, list) and all(isinstance(x, str) for x in raw_asrt))):
                raise ValidationError(f"`{block_name}[{idx}].assert` 必须是字符串或字符串数组")
        for num_k in ("delay_ms", "sleep_ms", "retry_delay_ms"):
            if step.get(num_k) is not None:
                try:
                    if float(step[num_k]) < 0:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ValidationError(f"`{block_name}[{idx}].{num_k}` 必须是非负数字") from exc
        if step.get("retry") is not None:
            if isinstance(step["retry"], bool) or not isinstance(step["retry"], int) or step["retry"] < 0:
                raise ValidationError(f"`{block_name}[{idx}].retry` 必须是非负整数")
        if "stdin" in step and "stdin_json" in step and step["stdin"] is not None and step["stdin_json"] is not None:
            raise ValidationError(f"`{block_name}[{idx}]` 不能同时设置 `stdin` 与 `stdin_json`")
        explicit_id = step.get("id")
        if explicit_id is not None:
            sid = str(explicit_id).strip()
            if not sid:
                raise ValidationError(f"`{block_name}[{idx}].id` 不能为空白")
            if not has_loop and sid in seen_ids:
                raise ValidationError(f"flow 中存在重复的步骤 id: {sid!r}")
            seen_ids.add(sid)


def _validate_spec_structure(spec: dict[str, Any]) -> None:
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValidationError("flow 规格必须包含非空数组 `steps`")
    seen_ids: set[str] = set()
    for block_name in ("steps", "on_error", "finally"):
        items = spec.get(block_name)
        if items is None:
            continue
        if not isinstance(items, list):
            raise ValidationError(f"`{block_name}` 必须是数组")
        _validate_step_list(
            items,
            block_name,
            seen_ids,
            allow_compensate=(block_name == "steps"),
        )

    if "compensation_stop_on_error" in spec and not isinstance(spec["compensation_stop_on_error"], bool):
        raise ValidationError("`compensation_stop_on_error` 必须是布尔值")

    vars_obj = spec.get("vars")
    if vars_obj is not None and not isinstance(vars_obj, dict):
        raise ValidationError("`vars` 必须是 JSON 对象")


def _parse_path_tokens(expr: str) -> list[str | int]:
    tokens: list[str | int] = []
    i = 0
    n = len(expr)
    while i < n:
        if expr[i] == ".":
            i += 1
            continue
        if expr[i] == "[":
            end = expr.find("]", i + 1)
            if end < 0:
                raise UsageError(f"表达式括号未闭合: `${{{expr}}}`")
            inner = expr[i + 1 : end].strip()
            if (inner.startswith("'") and inner.endswith("'")) or (inner.startswith('"') and inner.endswith('"')):
                tokens.append(inner[1:-1])
            else:
                try:
                    tokens.append(int(inner))
                except ValueError as exc:
                    raise UsageError(f"非法数组下标 `[{inner}]` in `${{{expr}}}`") from exc
            i = end + 1
        else:
            j = i
            while j < n and expr[j] not in ".[":
                j += 1
            tokens.append(expr[i:j])
            i = j
    return tokens


def _lookup_path(expr: str, ctx: dict[str, Any]) -> Any:
    parts = _parse_path_tokens(expr)
    if len(parts) < 2:
        raise UsageError(f"非法变量表达式 `${{{expr}}}`（应以 `vars.<k>` 或 `steps.<id>.<field>` 开头）")

    root_ns = str(parts[0])
    if root_ns == "vars":
        cur: Any = ctx["vars"]
        rest = parts[1:]
    elif root_ns == "loop":
        if "loop" not in ctx:
            raise UsageError(f"表达式 `${{{expr}}}` 仅可在 foreach/repeat/while 循环体内使用")
        cur = ctx["loop"]
        rest = parts[1:]
    elif root_ns == "steps":
        step_id = str(parts[1])
        if step_id not in ctx["steps"]:
            raise UsageError(f"引用了尚未执行或不存在的步骤结果 `${{{expr}}}`")
        cur = ctx["steps"][step_id]
        rest = parts[2:]
    else:
        raise UsageError(f"不支持的命名空间 `{root_ns}`（仅支持 `vars.*`、`loop.*` 与 `steps.*`）")

    for seg in rest:
        if isinstance(seg, int):
            if not isinstance(cur, (list, tuple)):
                raise UsageError(f"表达式 `${{{expr}}}` 对非数组对象执行下标 `[{seg}]`")
            try:
                cur = cur[seg]
            except IndexError as exc:
                raise UsageError(f"表达式 `${{{expr}}}` 下标越界: `[{seg}]`") from exc
        else:
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            else:
                raise UsageError(f"表达式 `${{{expr}}}` 在字段 `{seg}` 处不存在")
    return cur


def _format_scalar(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False, separators=(",", ":"))
    return str(val)


def _resolve_value(val: Any, ctx: dict[str, Any], *, preserve_types: bool = False) -> Any:
    if isinstance(val, str):
        full_m = _EXPR_FULL_RE.match(val.strip()) if preserve_types else None
        if full_m and val == val.strip():
            return _lookup_path(full_m.group(1), ctx)
        return _EXPR_PART_RE.sub(lambda m: _format_scalar(_lookup_path(m.group(1), ctx)), val)
    if isinstance(val, list):
        return [_resolve_value(item, ctx, preserve_types=preserve_types) for item in val]
    if isinstance(val, dict):
        return {str(k): _resolve_value(v, ctx, preserve_types=preserve_types) for k, v in val.items()}
    return val


def _is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        low = val.strip().lower()
        return low not in ("", "false", "0", "no", "null", "none")
    return bool(val)


def _to_float_or_none(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(str(val).strip())
    except (TypeError, ValueError):
        return None
    return num if (num == num and abs(num) != float("inf")) else None


def _eval_when(raw_when: Any, ctx: dict[str, Any]) -> bool:
    if raw_when is None:
        return True
    if not isinstance(raw_when, str):
        return _is_truthy(raw_when)
    expr = raw_when.strip()
    if not expr:
        return True
    negate = False
    if expr.startswith("not "):
        negate = True
        expr = expr[4:].strip()
    elif expr.startswith("!"):
        negate = True
        expr = expr[1:].strip()

    def _resolve_operand(raw_op: str) -> Any:
        s = raw_op.strip()
        if _EXPR_PART_RE.search(s):
            return _resolve_value(s, ctx, preserve_types=True)
        return s.strip("'\"")

    result: bool
    for op in (">=", "<=", "!=", "==", ">", "<", " contains "):
        if op in expr:
            left_raw, right_raw = expr.split(op, 1)
            left_val = _resolve_operand(left_raw)
            right_val = _resolve_operand(right_raw)
            if op == " contains ":
                if isinstance(left_val, (list, tuple, dict)):
                    result = right_val in left_val or _format_scalar(right_val) in left_val
                else:
                    result = _format_scalar(right_val) in _format_scalar(left_val)
                return (not result) if negate else result
            lf, rf = _to_float_or_none(left_val), _to_float_or_none(right_val)
            if lf is not None and rf is not None:
                if op == "==":
                    result = abs(lf - rf) < 1e-9
                elif op == "!=":
                    result = abs(lf - rf) >= 1e-9
                elif op == ">=":
                    result = lf >= rf
                elif op == "<=":
                    result = lf <= rf
                elif op == ">":
                    result = lf > rf
                else:
                    result = lf < rf
            else:
                eq = _format_scalar(left_val).lower() == _format_scalar(right_val).lower()
                if op == "==":
                    result = eq
                elif op == "!=":
                    result = not eq
                else:
                    raise UsageError(f"数值比较 `{op}` 的操作数不是有效数字: {left_val!r} vs {right_val!r}")
            return (not result) if negate else result

    resolved = _resolve_value(expr, ctx, preserve_types=True)
    result = _is_truthy(resolved)
    return (not result) if negate else result


def _run_step_assertions(step: dict[str, Any], ctx: dict[str, Any]) -> str | None:
    raw = step.get("assert")
    if raw is None:
        return None
    exprs = [raw] if isinstance(raw, str) else list(raw)
    for expr in exprs:
        try:
            passed = _eval_when(expr, ctx)
        except CliError as exc:
            return f"断言求值错误 ({expr}): {exc}"
        if not passed:
            return f"断言未通过: {expr}"
    return None


def _compare_gate(actual: Any, op: str, expected: Any) -> bool:
    """Evaluate one comparison; never mutates state. Raises UsageError on bad operands."""
    if op == "contains":
        if isinstance(actual, (list, tuple)):
            if expected in actual:
                return True
            return _format_scalar(expected) in actual
        if isinstance(actual, dict):
            if expected in actual:
                return True
            return _format_scalar(expected) in actual
        return _format_scalar(expected) in _format_scalar(actual)

    if op in (">", ">=", "<", "<="):
        left = _to_float_or_none(actual)
        right = _to_float_or_none(expected)
        if left is None or right is None:
            raise UsageError(f"gate 数值比较 `{op}` 的操作数不是有效数字: {actual!r} vs {expected!r}")
        if op == ">":
            return left > right
        if op == ">=":
            return left >= right
        if op == "<":
            return left < right
        return left <= right

    left = _to_float_or_none(actual)
    right = _to_float_or_none(expected)
    if left is not None and right is not None:
        equal = abs(left - right) < 1e-9
    else:
        equal = _format_scalar(actual).lower() == _format_scalar(expected).lower()
    return equal if op == "==" else not equal


def _eval_gate_condition(cond: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Evaluate a gate condition tree against the current flow context.

    Missing ``vars``/``loop`` paths are treated as "not exists" for
    ``exists``/``not_exists``; every other operator records a failed leaf with
    an error instead of aborting the whole flow at an unsafe boundary.
    """
    if "not" in cond:
        passed, detail = _eval_gate_condition(cond["not"], ctx)
        return (not passed), {"op": "not", "passed": not passed, "conditions": [detail]}

    for key in ("all", "any"):
        if key in cond:
            results = [_eval_gate_condition(child, ctx) for child in cond[key]]
            passed = all(item[0] for item in results) if key == "all" else any(item[0] for item in results)
            return passed, {"op": key, "passed": passed, "conditions": [item[1] for item in results]}

    op = str(cond.get("op"))
    raw_from = cond.get("from")
    detail: dict[str, Any] = {"op": op}
    try:
        actual = _resolve_value(raw_from, ctx, preserve_types=True)
    except CliError as exc:
        if op == "exists":
            return False, {**detail, "from": raw_from, "exists": False, "passed": False}
        if op == "not_exists":
            return True, {**detail, "from": raw_from, "exists": False, "passed": True}
        return False, {**detail, "from": raw_from, "error": str(exc), "passed": False}

    detail["from"] = raw_from
    detail["actual"] = actual
    if op == "exists":
        passed = actual is not None
        detail.update({"exists": passed, "passed": passed})
        return passed, detail
    if op == "not_exists":
        passed = actual is None
        detail.update({"exists": not passed, "passed": passed})
        return passed, detail

    if "value" in cond:
        try:
            expected = _resolve_value(cond["value"], ctx, preserve_types=True)
        except CliError as exc:
            detail.update({"expected": cond.get("value"), "error": str(exc), "passed": False})
            return False, detail
    else:
        expected = None
    detail["expected"] = expected
    try:
        passed = _compare_gate(actual, op, expected)
    except CliError as exc:
        detail.update({"error": str(exc), "passed": False})
        return False, detail
    detail["passed"] = passed
    return passed, detail


def _clean_step_args(raw_args: list[Any], ctx: dict[str, Any]) -> list[str]:
    resolved_tokens = [_format_scalar(_resolve_value(str(tok), ctx, preserve_types=False)) for tok in raw_args]
    cleaned: list[str] = []
    skip_next = False
    for tok in resolved_tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in _GLOBAL_STRIP_WITH_VALUE:
            skip_next = True
            continue
        if any(tok.startswith(flag + "=") for flag in _GLOBAL_STRIP_WITH_VALUE):
            continue
        if tok in _GLOBAL_STRIP_FLAGS:
            continue
        cleaned.append(tok)
    if not cleaned:
        raise UsageError("flow 步骤 args 清洗后为空")
    return cleaned


def _execute_step(
    cfg: RuntimeConfig,
    parser: Any,
    step: dict[str, Any],
    default_id: str,
    ctx: dict[str, Any],
    *,
    verbose: bool,
    trace_id: str | None = None,
) -> dict[str, Any]:
    from .. import history_store as hs

    step_id = str(step.get("id") or default_id).strip()
    t0 = time.monotonic()
    if _external_cancel_requested(ctx):
        raise _FlowCancelled(step_id, f"external cancel before step {step_id}")
    if progress_channel.get_control_context() is not None:
        _control_checkpoint(step_id, f"before step {step_id}")

    if not _eval_when(step.get("when"), ctx):
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "skipped",
            "ok": True,
            "returncode": 0,
            "phase": "ok",
            "skipped": True,
            "data": {},
            "error": None,
        }
        return {
            "id": step_id,
            "op": "skipped",
            "ok": True,
            "returncode": 0,
            "skipped": True,
            "duration_ms": 0.0,
        }

    if step.get("delay_ms"):
        time.sleep(float(step["delay_ms"]) / 1000.0)

    # Loop step (foreach / repeat / while + break_when/until early stop)
    if any(step.get(k) is not None for k in ("foreach", "repeat", "while")):
        alias = str(step.get("as") or "item").strip()
        raw_children = step.get("steps")
        if raw_children:
            body_steps = list(raw_children)
        else:
            single = {k: v for k, v in step.items() if k not in ("foreach", "repeat", "while", "as", "steps", "max_iterations", "break_when", "until", "when", "id", "delay_ms", "continue_on_error", "expose", "compensate")}
            single["id"] = f"{step_id}_body"
            body_steps = [single]

        max_cap = int(step.get("max_iterations") or (int(step["repeat"]) if step.get("repeat") is not None else 100))
        break_expr = step.get("break_when") if step.get("break_when") is not None else step.get("until")
        while_expr = step.get("while")
        stop_body_on_error = bool(step.get("stop_on_error", True))

        if step.get("foreach") is not None:
            resolved_items = _resolve_value(step["foreach"], ctx, preserve_types=True)
            if not isinstance(resolved_items, (list, tuple)):
                raise UsageError(f"步骤 `{step_id}` 的 foreach 解析结果必须为列表，实际为 {type(resolved_items).__name__}")
            iter_values: list[Any] = list(resolved_items)[:max_cap]
        elif step.get("repeat") is not None:
            iter_values = list(range(min(int(step["repeat"]), max_cap)))
        else:
            iter_values = list(range(max_cap))

        had_prev_var = alias in ctx["vars"]
        prev_var_val = ctx["vars"].get(alias)
        prev_loop = ctx.get("loop")

        iter_records: list[dict[str, Any]] = []
        stopped_early = False
        stop_reason: str | None = None
        loop_fail: dict[str, Any] | None = None
        loop_cancelled = False

        try:
            for idx, item_val in enumerate(iter_values):
                if _external_cancel_requested(ctx):
                    loop_cancelled = True
                    stopped_early = True
                    stop_reason = "cancelled"
                    break
                if progress_channel.get_control_context() is not None:
                    try:
                        _control_checkpoint(
                            step_id, f"before iteration {idx + 1} of {step_id}"
                        )
                    except _FlowCancelled:
                        loop_cancelled = True
                        stopped_early = True
                        stop_reason = "cancelled"
                        break
                ctx["vars"][alias] = item_val
                ctx["loop"] = {"item": item_val, "index": idx, "iteration": idx + 1}
                if while_expr is not None and not _eval_when(while_expr, ctx):
                    stopped_early = True
                    stop_reason = "while_false"
                    break

                child_rows: list[dict[str, Any]] = []
                iter_ok = True
                iter_cancelled = False
                for cidx, cstep in enumerate(body_steps):
                    child_id = f"{step_id}_{idx + 1}_{cidx + 1}"
                    try:
                        crow = _execute_step(
                            cfg,
                            parser,
                            cstep,
                            child_id,
                            ctx,
                            verbose=verbose,
                            trace_id=trace_id,
                        )
                    except _FlowCancelled:
                        crow = {
                            "id": str(cstep.get("id") or child_id),
                            "op": "flow.cancelled",
                            "ok": False,
                            "returncode": 130,
                            "phase": "cancelled",
                            "cancelled": True,
                            "error": "flow 已取消",
                            "duration_ms": 0.0,
                        }
                        ctx["steps"][crow["id"]] = {**crow, "data": {}}
                    child_rows.append(crow)
                    if crow.get("cancelled"):
                        iter_cancelled = True
                        break
                    if not crow["ok"]:
                        iter_ok = False
                        if loop_fail is None:
                            loop_fail = crow
                        if stop_body_on_error and not bool(cstep.get("continue_on_error", False)):
                            break

                iter_records.append({
                    "index": idx,
                    "iteration": idx + 1,
                    "item": item_val,
                    "ok": iter_ok and not iter_cancelled,
                    "steps": child_rows,
                })
                if iter_cancelled:
                    loop_cancelled = True
                    stopped_early = True
                    stop_reason = "cancelled"
                    break
                if not iter_ok and stop_body_on_error and not bool(step.get("continue_on_error", False)):
                    stop_reason = "step_error"
                    break
                if break_expr is not None and _eval_when(break_expr, ctx):
                    stopped_early = True
                    stop_reason = "break_when"
                    break
        finally:
            if had_prev_var:
                ctx["vars"][alias] = prev_var_val
            else:
                ctx["vars"].pop(alias, None)
            if prev_loop is not None:
                ctx["loop"] = prev_loop
            else:
                ctx.pop("loop", None)

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        loop_data: dict[str, Any] = {
            "iterations_total": len(iter_values) if step.get("foreach") is not None else len(iter_records),
            "iterations_run": len(iter_records),
            "stopped_early": stopped_early,
            "stop_reason": stop_reason,
            "last_item": iter_records[-1]["item"] if iter_records else None,
            "results": iter_records,
        }
        if loop_cancelled:
            loop_data["cancelled"] = True
            overall_ok = False
            rc = 130
            phase = "cancelled"
            err_msg = "flow 已取消"
        else:
            overall_ok = loop_fail is None
            rc = 0 if overall_ok else int(loop_fail.get("returncode") or 1)
            phase = "ok" if overall_ok else str(loop_fail.get("phase") or "runtime")
            err_msg = None if overall_ok else f"循环步骤失败: {loop_fail.get('error')}"
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "flow.loop",
            "ok": overall_ok,
            "returncode": rc,
            "phase": phase,
            "data": loop_data,
            "error": err_msg,
        }
        row = {
            "id": step_id,
            "op": "flow.loop",
            "ok": overall_ok,
            "returncode": rc,
            "duration_ms": elapsed_ms,
        }
        if loop_cancelled:
            row["cancelled"] = True
        if not overall_ok:
            row["phase"] = phase
            row["error"] = err_msg
        if verbose or (not overall_ok) or bool(step.get("expose", True)):
            row["data"] = loop_data
        return row

    # Pure gate step (no args, no side effects). Read-only composable primitive.
    if step.get("gate") is not None:
        passed, detail = _eval_gate_condition(step["gate"], ctx)
        on_fail = str(step.get("on_fail") or "stop").strip().lower()
        failure = step.get("failure")
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        gate_data: dict[str, Any] = {"passed": passed, "on_fail": on_fail, **detail}
        if passed:
            ok, rc, phase, err_msg = True, 0, "ok", None
        elif on_fail == "continue":
            # Advisory gate: records the false result but does not fail the flow.
            ok, rc, phase = True, 0, "ok"
            err_msg = None
            gate_data["advisory"] = True
            if failure:
                gate_data["failure"] = str(failure)
        else:
            ok, rc, phase = False, 4, "validation"
            err_msg = str(failure) if failure else "gate 条件未通过"
            gate_data["failure"] = err_msg
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "flow.gate",
            "ok": ok,
            "returncode": rc,
            "phase": phase,
            "data": gate_data,
            "error": err_msg,
        }
        row: dict[str, Any] = {
            "id": step_id,
            "op": "flow.gate",
            "ok": ok,
            "returncode": rc,
            "duration_ms": elapsed_ms,
        }
        if not ok:
            row["phase"] = phase
            row["error"] = err_msg
        if verbose or not ok or bool(step.get("expose", False)) or not passed:
            row["data"] = gate_data
        return row

    # Pure sleep step (no args)
    if not step.get("args") and step.get("sleep_ms") is not None:
        ms_val = float(step["sleep_ms"])
        controlled = (
            progress_channel.get_control_context() is not None
            or ctx.get("_flow_run_id") is not None
        )
        if controlled:
            # Slice long sleeps so cancel/pause is honored promptly at a safe
            # boundary (no state to unwind; interruption is harmless).
            deadline = time.monotonic() + max(0.0, ms_val / 1000.0)
            while True:
                if _external_cancel_requested(ctx):
                    raise _FlowCancelled(step_id, f"external cancel in sleep step {step_id}")
                if progress_channel.get_control_context() is not None:
                    _control_checkpoint(step_id, f"sleep step {step_id}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.2, remaining))
        else:
            time.sleep(ms_val / 1000.0)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        data_dict: dict[str, Any] = {"slept_ms": ms_val}
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "flow.sleep",
            "ok": True,
            "returncode": 0,
            "phase": "ok",
            "data": data_dict,
            "error": None,
        }
        row = {"id": step_id, "op": "flow.sleep", "ok": True, "returncode": 0, "duration_ms": elapsed_ms}
        if verbose or bool(step.get("expose", False)):
            row["data"] = data_dict
        return row

    # Pure assertion step (no args)
    if not step.get("args") and step.get("assert") is not None:
        assert_err = _run_step_assertions(step, ctx)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        ok = assert_err is None
        rc = 0 if ok else 4
        phase = "ok" if ok else "validation"
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "flow.assert",
            "ok": ok,
            "returncode": rc,
            "phase": phase,
            "data": {"passed": ok},
            "error": assert_err,
        }
        row = {"id": step_id, "op": "flow.assert", "ok": ok, "returncode": rc, "duration_ms": elapsed_ms}
        if not ok:
            row["phase"] = phase
            row["error"] = assert_err
        return row

    max_attempts = 1 + int(step.get("retry") or 0)
    retry_delay_s = float(step.get("retry_delay_ms") if step.get("retry_delay_ms") is not None else 200.0) / 1000.0

    step_argv = _clean_step_args(step["args"], ctx)

    stdin_text: str | None = None
    if step.get("stdin_json") is not None:
        resolved_obj = _resolve_value(step["stdin_json"], ctx, preserve_types=True)
        stdin_text = json.dumps(resolved_obj, ensure_ascii=False)
    elif step.get("stdin") is not None:
        stdin_text = _format_scalar(_resolve_value(str(step["stdin"]), ctx, preserve_types=False))

    parse_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(parse_err):
            args = parser.parse_args(step_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        lines = parse_err.getvalue().strip().splitlines()
        err_msg = lines[-1] if lines else f"参数解析失败: {' '.join(step_argv[:3])}"
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": "cli.parse",
            "ok": False,
            "returncode": code,
            "phase": "parse",
            "data": {},
            "error": err_msg,
        }
        return {
            "id": step_id,
            "op": "cli.parse",
            "ok": False,
            "returncode": code,
            "phase": "parse",
            "error": err_msg,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    op = getattr(args, "op", "cli")
    if op in _DISALLOWED_STEP_OPS:
        err_msg = f"flow 步骤内禁止嵌套/调度控制命令 `{op}`"
        ctx["steps"][step_id] = {
            "id": step_id,
            "op": op,
            "ok": False,
            "returncode": 2,
            "phase": "parse",
            "data": {},
            "error": err_msg,
        }
        return {
            "id": step_id,
            "op": op,
            "ok": False,
            "returncode": 2,
            "phase": "parse",
            "error": err_msg,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    # Inherit RuntimeConfig paths unless overridden explicitly
    setattr(args, "bin_dir", str(cfg.bin_dir))
    setattr(args, "project_dir", str(cfg.project_dir))
    setattr(args, "state_dir", str(cfg.state_dir))

    rc = 0
    phase = "ok"
    data_dict = {}
    err_msg: str | None = None
    attempts_used = 0
    for attempt in range(1, max_attempts + 1):
        attempts_used = attempt
        old_stdin = sys.stdin
        if stdin_text is not None:
            sys.stdin = io.StringIO(stdin_text)
        try:
            if any(hasattr(args, key) for key in ("transport", "execution", "runtime_target")):
                step_route = normalize_route(
                    transport=getattr(args, "transport", None),
                    execution=getattr(args, "execution", None),
                    target=getattr(args, "runtime_target", None),
                )
                with use_route(step_route):
                    res = args.handler(args)
            else:
                res = args.handler(args)
            rc = int(res.returncode)
            phase = res.phase if rc != 0 else "ok"
            data_dict = dict(res.data)
            err_msg = res.error
        except CliError as exc:
            rc = int(exc.returncode)
            phase = exc.phase
            data_dict = dict(exc.details)
            err_msg = str(exc)
        except Exception as exc:  # noqa: BLE001
            rc = 5
            phase = "internal"
            data_dict = {}
            err_msg = f"{type(exc).__name__}: {exc}"
        finally:
            sys.stdin = old_stdin

        ctx["steps"][step_id] = {
            "id": step_id,
            "op": op,
            "ok": rc == 0,
            "returncode": rc,
            "phase": phase,
            "data": data_dict,
            "error": err_msg,
        }
        if rc == 0 and step.get("assert") is not None:
            assert_err = _run_step_assertions(step, ctx)
            if assert_err is not None:
                rc = 4
                phase = "validation"
                err_msg = assert_err
                ctx["steps"][step_id]["ok"] = False
                ctx["steps"][step_id]["returncode"] = 4
                ctx["steps"][step_id]["phase"] = "validation"
                ctx["steps"][step_id]["error"] = assert_err

        if rc == 0:
            break
        if attempt < max_attempts and retry_delay_s > 0:
            time.sleep(retry_delay_s)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    step_ok = rc == 0
    ev = hs.record_event(
        cfg,
        op=op,
        dispatch="flow_step",
        argv=step_argv,
        args=args,
        returncode=rc,
        phase=phase,
        data=data_dict,
        error=err_msg,
        duration_ms=elapsed_ms,
        output_bytes=hs.estimate_json_bytes({"data": data_dict}, compact=True),
        trace_id=trace_id,
    )
    if ev is not None:
        if ev.get("mutating"):
            ctx["mutating_count"] = int(ctx.get("mutating_count", 0)) + 1
        if ev.get("project"):
            ctx.setdefault("projects", set()).add(str(ev["project"]))
    ctx["steps"][step_id] = {
        "id": step_id,
        "op": op,
        "ok": step_ok,
        "returncode": rc,
        "phase": phase,
        "data": data_dict,
        "error": err_msg,
    }
    row: dict[str, Any] = {
        "id": step_id,
        "op": op,
        "ok": step_ok,
        "returncode": rc,
        "duration_ms": elapsed_ms,
    }
    if attempts_used > 1:
        row["attempts"] = attempts_used
    if not step_ok:
        row["phase"] = phase
        row["error"] = err_msg
    if verbose or (not step_ok) or bool(step.get("expose", False)):
        row["data"] = data_dict
    return row


_COMPENSATION_ERROR_OP = "flow.compensation"


def _compensation_plan_from_results(
    steps: list[dict[str, Any]],
    step_ids: list[str],
    step_results: dict[str, Any],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Collect compensations for top-level steps that completed successfully.

    The failing step itself is not compensated: only steps that actually ran and
    returned ``ok`` are eligible.  ``skipped`` steps never executed, so they are
    excluded as well.  Returned in forward execution order; callers reverse it.
    """
    plan: list[tuple[str, list[dict[str, Any]]]] = []
    for idx, step in enumerate(steps):
        compensate = step.get("compensate")
        if not isinstance(compensate, list) or not compensate:
            continue
        sid = step_ids[idx]
        result = step_results.get(sid)
        if isinstance(result, dict) and result.get("ok") and not result.get("skipped"):
            plan.append((sid, compensate))
    return plan


def _execute_compensations(
    cfg: RuntimeConfig,
    parser: Any,
    plan: list[tuple[str, list[dict[str, Any]]]],
    ctx: dict[str, Any],
    *,
    verbose: bool,
    trace_id: str | None,
    stop_on_error: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run one compensation plan in reverse step order.

    Compensation is best-effort by default: every declared compensation runs even
    when an earlier one fails, and each failure is recorded separately.  Setting
    ``compensation_stop_on_error`` (or a compensation step's own
    ``continue_on_error: false``) stops the remaining compensations.  Failures
    from compensation are never allowed to mask the original step failure.
    """
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    stopped = False
    for owner_id, steps in reversed(plan):
        if stopped:
            break
        for idx, cstep in enumerate(steps):
            cid = str(cstep.get("id") or f"compensate_{owner_id}_{idx + 1}").strip()
            try:
                row = _execute_step(
                    cfg, parser, cstep, cid, ctx,
                    verbose=verbose, trace_id=trace_id,
                )
            except Exception as exc:  # noqa: BLE001 - compensation must never mask the original error
                if isinstance(exc, CliError):
                    rc, phase, err = int(exc.returncode), exc.phase, str(exc)
                else:
                    rc, phase, err = 5, "internal", f"{type(exc).__name__}: {exc}"
                row = {
                    "id": cid,
                    "op": _COMPENSATION_ERROR_OP,
                    "ok": False,
                    "returncode": rc,
                    "phase": phase,
                    "error": err,
                    "duration_ms": 0.0,
                }
            row["compensation"] = True
            row["for_step"] = owner_id
            results.append(row)
            if not row.get("ok", False) and not row.get("skipped"):
                errors.append({
                    "id": row.get("id"),
                    "operation": row.get("op"),
                    "phase": row.get("phase"),
                    "returncode": int(row.get("returncode") or 5),
                    "error": row.get("error"),
                    "for_step": owner_id,
                })
                if stop_on_error and not bool(cstep.get("continue_on_error", False)):
                    stopped = True
                    break
    return results, errors


# Planning is deliberately independent of dispatch/history/host clients. The caller
# supplies the existing parser and a registry adapter, not a second command list.
_PATH_EXPR_RE = re.compile(r"^[^.[\]\s]+(?:\.[^.[\]\s]+|\[(?:-?\d+|'[^']*'|\"[^\"]*\")\])*$")
_RUNTIME_FIELDS = frozenset({"id", "op", "ok", "returncode", "phase", "skipped", "data", "error"})


def _plan_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Preserve validation of known values but defer runtime-only typed arguments."""
    cloned = copy.deepcopy(parser)

    class DeferredChoices:
        def __init__(self, choices: Any) -> None:
            self.choices = choices

        def __contains__(self, value: Any) -> bool:
            return (isinstance(value, str) and bool(_EXPR_PART_RE.search(value))) or value in self.choices

        def __iter__(self):
            return iter(self.choices)

    def visit(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    visit(child)
            else:
                if action.type is not None:
                    original = action.type
                    action.type = lambda value, convert=original: value if _EXPR_PART_RE.search(value) else convert(value)
                if action.choices is not None:
                    action.choices = DeferredChoices(action.choices)
    visit(cloned)
    return cloned


def _gate_static_result(
    cond: dict[str, Any],
    resolve: Any,
    ctx: dict[str, Any],
    available: set[str],
    deferred: set[str],
) -> bool | None:
    """Best-effort offline gate evaluation; ``None`` means runtime-only."""

    def is_deferred(value: Any) -> bool:
        return isinstance(value, str) and bool(_EXPR_PART_RE.search(value))

    if "not" in cond:
        result = _gate_static_result(cond["not"], resolve, ctx, available, deferred)
        return None if result is None else (not result)

    for key in ("all", "any"):
        if key in cond:
            values = [
                _gate_static_result(child, resolve, ctx, available, deferred)
                for child in cond[key]
            ]
            if any(value is None for value in values):
                return None
            return all(values) if key == "all" else any(values)

    op = str(cond.get("op"))
    raw_from = cond.get("from")
    if op in _GATE_NO_VALUE_OPS:
        # A reference to a *future/unavailable* step is a hard validation error;
        # a missing var/loop key is exactly what exists/not_exists is for.
        allow_missing = True
        if isinstance(raw_from, str):
            full = _EXPR_FULL_RE.match(raw_from.strip())
            if full:
                try:
                    parts = _parse_path_tokens(full.group(1))
                except CliError:
                    parts = []
                if parts and str(parts[0]) == "steps":
                    allow_missing = len(parts) >= 2 and str(parts[1]) in available
                    if not allow_missing:
                        resolve(raw_from, ctx, available, deferred)  # raise
        try:
            actual = resolve(raw_from, ctx, available, deferred)
        except ValidationError:
            if not allow_missing:
                raise
            return op == "not_exists"
        if is_deferred(actual):
            return None
        exists = actual is not None
        return exists if op == "exists" else not exists

    actual = resolve(raw_from, ctx, available, deferred)
    expected = resolve(cond.get("value"), ctx, available, deferred)
    if is_deferred(actual) or is_deferred(expected):
        return None
    try:
        return _compare_gate(actual, op, expected)
    except CliError as exc:
        raise ValidationError(f"gate 条件无法静态求值: {exc}") from exc


def plan_flow_spec(
    spec: dict[str, Any],
    *,
    parser: argparse.ArgumentParser,
    operations: dict[str, dict[str, Any]],
    vars_list: list[str] | None = None,
    max_expanded_steps: int = 1000,
) -> dict[str, Any]:
    """Validate and statically expand the existing flow DSL without executing it.

    ``operations`` is an injected registry view keyed by parser ``op``. Each entry
    requires ``mutating: bool``, ``effect_tier: str`` and
    ``required_capabilities: list[str]``. Optional ``side_effects``, ``cleanup``,
    ``checkpoint`` and ``supports_rollback`` enrich the conservative summary.
    Effects describe *potential execution*, never evidence of an applied write.
    Runtime references and while/dynamic-foreach bodies remain explicit templates;
    actual transport and runtime result schemas cannot be inferred offline.
    No handlers, type/range probes, history writers or host clients are called.
    """
    if not isinstance(spec, dict):
        raise ValidationError("flow 规格必须是 JSON 对象")
    if isinstance(max_expanded_steps, bool) or not isinstance(max_expanded_steps, int) or max_expanded_steps <= 0:
        raise UsageError("max_expanded_steps 必须是正整数")
    _validate_spec_structure(spec)
    variables = copy.deepcopy(spec.get("vars") or {})
    variables.update(_parse_var_overrides(vars_list))
    parse_only = _plan_parser(parser)
    rows: list[dict[str, Any]] = []
    declared: set[str] = set()

    def resolve(value: Any, ctx: dict[str, Any], available: set[str], deferred: set[str]) -> Any:
        if isinstance(value, list):
            return [resolve(v, ctx, available, deferred) for v in value]
        if isinstance(value, dict):
            return {k: resolve(v, ctx, available, deferred) for k, v in value.items()}
        if not isinstance(value, str):
            return value
        matches = list(_EXPR_PART_RE.finditer(value))
        if "${" in _EXPR_PART_RE.sub("", value):
            raise ValidationError(f"未闭合或空的 flow 引用: {value!r}")
        replacements: dict[str, Any] = {}
        for match in matches:
            expr = match.group(1)
            if not _PATH_EXPR_RE.fullmatch(expr):
                raise ValidationError(f"非法引用路径: ${{{expr}}}")
            parts = _parse_path_tokens(expr)
            if len(parts) < 2:
                raise ValidationError(f"引用必须带命名空间和字段: ${{{expr}}}")
            root = parts[0]
            if root == "steps":
                sid = str(parts[1])
                if sid not in available:
                    raise ValidationError(f"引用了不存在、尚未执行或当前不可用的步骤: {sid}")
                if len(parts) > 2 and parts[2] not in _RUNTIME_FIELDS:
                    raise ValidationError(f"未知步骤结果字段: ${{{expr}}}")
                deferred.add(expr)
                continue
            if root not in ("vars", "loop"):
                raise ValidationError(f"不支持的引用命名空间: {root}")
            try:
                first = _lookup_path(f"{root}[{json.dumps(parts[1], ensure_ascii=False)}]", ctx)
                if isinstance(first, str) and _EXPR_PART_RE.search(first):
                    deferred.add(expr)
                    continue
                resolved = _lookup_path(expr, ctx)
            except CliError as exc:
                raise ValidationError(str(exc)) from exc
            # A dynamic loop binds symbolic values, not fabricated runtime data.
            if isinstance(resolved, str) and _EXPR_PART_RE.search(resolved):
                deferred.add(expr)
                continue
            replacements[expr] = resolved
        full = _EXPR_FULL_RE.fullmatch(value)
        if full and full.group(1) in replacements:
            return copy.deepcopy(replacements[full.group(1)])
        return _EXPR_PART_RE.sub(
            lambda m: _format_scalar(replacements[m.group(1)]) if m.group(1) in replacements else m.group(0), value
        )

    def condition(raw: Any, ctx: dict[str, Any], available: set[str], deferred: set[str]) -> bool | None:
        if raw is not None and not isinstance(raw, (str, bool, int, float)):
            raise ValidationError("条件必须是字符串、布尔或数字")
        resolved = resolve(raw, ctx, available, deferred)
        if isinstance(raw, str):
            expression = _EXPR_PART_RE.sub("value", raw).strip()
            if expression == "not":
                raise ValidationError(f"条件缺少操作数: {raw!r}")
            if expression.startswith("not "):
                expression = expression[4:].strip()
            elif expression.startswith("!") and not expression.startswith("!="):
                expression = expression[1:].strip()
            if raw.strip() and not expression:
                raise ValidationError(f"条件缺少操作数: {raw!r}")
            # The runner supports one comparison, not Python/JS expressions.
            operators = list(re.finditer(r"[<>!=]+| contains |&&|\|\||\band\b|\bor\b", expression))
            if operators:
                if len(operators) != 1 or operators[0].group() not in (">=", "<=", "!=", "==", ">", "<", " contains "):
                    raise ValidationError(f"不支持的条件语法: {raw!r}")
                op = operators[0]
                if not expression[:op.start()].strip() or not expression[op.end():].strip():
                    raise ValidationError(f"条件缺少操作数: {raw!r}")
            if isinstance(resolved, str) and _EXPR_PART_RE.search(resolved):
                return None
        try:
            return _eval_when(raw, ctx)
        except (CliError, TypeError) as exc:
            raise ValidationError(f"条件无法解析: {raw!r}: {exc}") from exc

    def walk(items: list[dict[str, Any]], block: str, prefix: str, ctx: dict[str, Any], available: set[str], *, template: bool = False, declare: bool = True) -> None:
        for idx, step in enumerate(items):
            sid = str(step.get("id") or f"{prefix}_{idx + 1}").strip()
            path = f"{block}/{idx + 1}:{sid}"
            if declare:
                if sid in declared:
                    raise ValidationError(f"flow 中存在重复的步骤 id（包括自动 id）: {sid}")
                declared.add(sid)
            if len(rows) >= max_expanded_steps:
                raise ValidationError(f"flow 展开超过 {max_expanded_steps} 步限制")
            for key in ("delay_ms", "sleep_ms", "retry_delay_ms"):
                if step.get(key) is not None and (isinstance(step[key], bool) or not math.isfinite(float(step[key]))):
                    raise ValidationError(f"步骤 {sid} 的 {key} 必须是有限非负数字")
            deferred: set[str] = set()
            when = condition(step.get("when"), ctx, available, deferred)
            loop_keys = [k for k in ("foreach", "repeat", "while") if step.get(k) is not None]
            if len(loop_keys) > 1:
                raise ValidationError(f"步骤 {sid} 不能同时声明多个循环指令")
            row: dict[str, Any] = {
                "id": sid, "plan_id": path, "block": block.split("/")[0],
                "status": "planned", "template": template,
                "when": {"expression": step.get("when"), "result": when},
                "assertions": copy.deepcopy(step.get("assert")),
                "retry": int(step.get("retry") or 0),
                "continue_on_error": bool(step.get("continue_on_error", False)),
                "operation": (
                    "flow.loop" if loop_keys
                    else "flow.gate" if step.get("gate") is not None
                    else "flow.sleep" if step.get("sleep_ms") is not None and not step.get("args")
                    else "flow.assert"
                ),
                "input": {}, "mutating": False, "effect_tier": "read_only",
                "required_capabilities": [], "side_effects": [],
                "transport": {"requested": {}, "actual": None},
                "checkpoint": False, "supports_rollback": False,
            }
            rows.append(row)
            if loop_keys:
                alias = str(step.get("as") or "item").strip()
                if not alias or any(c in alias for c in ".[]"):
                    raise ValidationError(f"非法循环变量名: {alias!r}")
                cap = int(step.get("max_iterations") or step.get("repeat") or 100)
                values = None
                if loop_keys[0] == "foreach":
                    values = resolve(step["foreach"], ctx, available, deferred)
                    if not isinstance(values, list):
                        if not (isinstance(values, str) and _EXPR_FULL_RE.fullmatch(values)):
                            raise ValidationError(f"步骤 {sid} 的 foreach 必须解析为数组")
                        values = None
                elif loop_keys[0] == "repeat":
                    values = range(min(step["repeat"], cap))
                dynamic = values is None
                row["loop"] = {"kind": loop_keys[0], "max_iterations": cap, "dynamic": dynamic}
                body = step.get("steps")
                if not body:
                    single = {k: v for k, v in step.items() if k not in ("foreach", "repeat", "while", "as", "steps", "max_iterations", "break_when", "until", "when", "id", "delay_ms", "continue_on_error", "expose", "compensate")}
                    single["id"] = f"{sid}_body"
                    body = [single]
                # Analyze even an empty foreach body once as an unexecuted template.
                count = 1 if dynamic else min(len(values), cap)
                row["loop"]["iterations"] = None if dynamic else count
                for iteration in range(max(1, count)):
                    child_ctx = copy.deepcopy(ctx)
                    item = "${loop.item}" if dynamic else values[iteration] if count else "${loop.item}"
                    child_ctx["vars"][alias] = item
                    child_ctx["loop"] = {"item": item, "index": "${loop.index}" if dynamic else iteration, "iteration": "${loop.iteration}" if dynamic else iteration + 1}
                    condition(step.get("while"), child_ctx, available, deferred)
                    iteration_available = available if count or dynamic else set(available)
                    walk(body, f"{path}/iteration_{iteration + 1}", f"{sid}_{iteration + 1}", child_ctx, iteration_available, template=template or dynamic or not count, declare=declare and iteration == 0)
                    condition(step.get("break_when", step.get("until")), child_ctx, iteration_available, deferred)
            else:
                if step.get("steps") is not None:
                    raise ValidationError(f"步骤 {sid} 的 steps 需要循环指令")
                if step.get("gate") is not None:
                    _validate_gate_condition(step["gate"], f"步骤 {sid}.gate")
                    row["gate"] = {
                        "result": _gate_static_result(
                            step["gate"], resolve, ctx, available, deferred
                        ),
                        "on_fail": str(step.get("on_fail") or "stop").strip().lower(),
                        "failure": step.get("failure"),
                    }
                if step.get("args"):
                    resolved_args = resolve(step["args"], ctx, available, deferred)
                    # Strip inherited global paths exactly as flow run does, but
                    # do not re-resolve symbolic result references.
                    argv = _strip_plan_args(resolved_args)
                    if any(t in ("-h", "--help", "--version") for t in argv):
                        raise ValidationError("flow 步骤不能使用 help/version 提前退出")
                    try:
                        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                            args = parse_only.parse_args(argv)
                    except (SystemExit, argparse.ArgumentError) as exc:
                        raise ValidationError(f"步骤 {sid} 参数不完整或无效: {argv}") from exc
                    op = getattr(args, "op", None)
                    if not op or op in _DISALLOWED_STEP_OPS:
                        raise ValidationError(f"flow 步骤不允许 operation: {op}")
                    meta = operations.get(op)
                    if not isinstance(meta, dict) or not isinstance(meta.get("mutating"), bool) or not isinstance(meta.get("effect_tier"), str) or not meta["effect_tier"] or not isinstance(meta.get("required_capabilities"), (list, tuple)) or not all(isinstance(c, str) and c for c in meta["required_capabilities"]):
                        raise ValidationError(f"operation {op} 缺少完整副作用/能力元数据")
                    if row["block"] == "finally" and meta["mutating"] and not meta.get("cleanup") and step.get("allow_mutating") is not True:
                        raise ValidationError(f"finally 写入步骤 {sid} 必须显式声明 allow_mutating=true")
                    effects = meta.get("side_effects", [])
                    if not isinstance(effects, (list, tuple)) or not all(isinstance(e, str) for e in effects):
                        raise ValidationError(f"operation {op} 的 side_effects 必须是字符串数组")
                    effect_tier = meta["effect_tier"]
                    if meta.get("supports_apply") and not getattr(args, "apply", False):
                        effect_tier = "previewed"
                    row.update({
                        "operation": op, "input": {"args": argv},
                        "mutating": meta["mutating"], "effect_tier": effect_tier,
                        "required_capabilities": sorted(set(meta["required_capabilities"])),
                        "side_effects": list(effects),
                        "checkpoint": bool(meta.get("checkpoint", False)),
                        "supports_rollback": bool(meta.get("supports_rollback", False)),
                        "targets": {k: v for k, v in vars(args).items() if k in ("project", "component", "instance", "attrs", "props", "name", "output")},
                        "transport": {
                            "requested": {
                                "transport": getattr(args, "transport", "auto"),
                                "execution": getattr(args, "execution", "auto"),
                                "target": getattr(args, "runtime_target", "auto"),
                            },
                            "actual": None,
                        },
                    })
                for key in ("stdin", "stdin_json", "sleep_ms"):
                    if step.get(key) is not None:
                        row["input"][key] = resolve(step[key], ctx, available, deferred)
            # Command assertions run after the step result is available; pure
            # assertions and loop-control conditions do not have a self result.
            assertion_available = available | {sid} if step.get("args") and not loop_keys else available
            assertions = step.get("assert")
            if assertions is not None:
                for expr in [assertions] if isinstance(assertions, str) else assertions:
                    condition(expr, ctx, assertion_available, deferred)
            row["dependencies"] = sorted({str(_parse_path_tokens(e)[1]) for e in deferred if (e.startswith("steps.") or e.startswith("steps[")) and str(_parse_path_tokens(e)[1]) != sid})
            row["deferred_references"] = sorted(deferred)
            available.add(sid)

    ctx = {"vars": variables, "steps": {}}
    available: set[str] = set()
    for block in ("steps", "on_error", "finally"):
        # on_error may not run. Its results must not be assumed available to finally.
        block_available = set(available)
        walk(spec.get(block) or [], block, "step" if block == "steps" else block, ctx, block_available)
        if block == "steps":
            available = block_available
    mutating = [row for row in rows if row["mutating"]]
    summary = {
        "mutating_steps": [r["plan_id"] for r in mutating],
        "effect_tiers": sorted({r["effect_tier"] for r in rows}),
        "side_effects": sorted({e for r in rows for e in r["side_effects"]}),
        "by_effect": {effect: [r["plan_id"] for r in rows if effect in r["side_effects"]] for effect in sorted({e for r in rows for e in r["side_effects"]})},
        "targets": [{"plan_id": r["plan_id"], "operation": r["operation"], "targets": r.get("targets", {}), "input": r["input"]} for r in mutating],
        "checkpoints": [r["plan_id"] for r in rows if r["checkpoint"]],
        "non_rollbackable_steps": [r["plan_id"] for r in mutating if not r["supports_rollback"]],
        "unknown_effect_steps": [r["plan_id"] for r in mutating if not r["side_effects"]],
    }
    return {
        "valid": True, "status": "planned", "effect_tier": "previewed", "applied": False,
        "vars": variables, "steps": rows, "steps_total": len(rows),
        "mutating": bool(mutating),
        "required_capabilities": sorted({c for r in rows for c in r["required_capabilities"]}),
        "side_effect_summary": summary,
        "warnings": ["Runtime results, actual transport and rollback success are not verified by a static plan."],
    }


def _strip_plan_args(args: list[Any]) -> list[str]:
    """Same global-argument inheritance as run, without evaluating references."""
    out: list[str] = []
    skip = False
    for value in args:
        token = _format_scalar(value)
        if skip:
            skip = False
        elif token in _GLOBAL_STRIP_WITH_VALUE:
            skip = True
        elif token not in _GLOBAL_STRIP_FLAGS and not any(token.startswith(f + "=") for f in _GLOBAL_STRIP_WITH_VALUE):
            out.append(token)
    if not out:
        raise ValidationError("flow 步骤 args 清洗后为空")
    return out


def validate_flow_spec(
    spec: dict[str, Any], *, parser: argparse.ArgumentParser,
    operations: dict[str, dict[str, Any]], vars_list: list[str] | None = None,
    max_expanded_steps: int = 1000,
) -> dict[str, Any]:
    """Return a JSON-safe validation receipt; invalid input raises ValidationError."""
    plan = plan_flow_spec(spec, parser=parser, operations=operations, vars_list=vars_list, max_expanded_steps=max_expanded_steps)
    return {k: plan[k] for k in ("valid", "effect_tier", "applied", "steps_total", "mutating", "required_capabilities", "side_effect_summary", "warnings")}


def flow_plan(
    cfg: RuntimeConfig, *, parser: argparse.ArgumentParser, operations: dict[str, dict[str, Any]],
    spec_file: str | None = None, spec_json: str | None = None, name: str | None = None,
    vars_list: list[str] | None = None,
) -> CommandResult:
    """Parser-ready adapter: load one source and return an offline plan envelope."""
    spec, source = _load_spec(cfg, spec_file=spec_file, spec_json=spec_json, name=name)
    data = plan_flow_spec(spec, parser=parser, operations=operations, vars_list=vars_list)
    data["source"] = source
    return CommandResult(data=data, text=f"flow 计划: {data['steps_total']} 步（未执行）")


def flow_validate(
    cfg: RuntimeConfig, *, parser: argparse.ArgumentParser, operations: dict[str, dict[str, Any]],
    spec_file: str | None = None, spec_json: str | None = None, name: str | None = None,
    vars_list: list[str] | None = None,
) -> CommandResult:
    """Parser-ready validation adapter using the same checks as flow_plan."""
    spec, source = _load_spec(cfg, spec_file=spec_file, spec_json=spec_json, name=name)
    data = validate_flow_spec(spec, parser=parser, operations=operations, vars_list=vars_list)
    data["source"] = source
    return CommandResult(data=data, text=f"flow 校验通过: {data['steps_total']} 步")


def _flow_operation_metadata() -> dict[str, dict[str, Any]]:
    """Read-only adapter of static command_registry metadata for Flow planning.

    The registry is imported lazily and never mutated. This mirrors the adapter
    used by ``flow plan``/``flow validate`` so ``flow run`` can produce the same
    offline plan without importing handlers or probing a host.
    """
    from .. import command_registry

    out: dict[str, dict[str, Any]] = {}
    for spec in command_registry.list_command_specs():
        capability = spec.capability
        required: list[str] = []
        if capability.requires_host:
            required.append("host")
        if capability.requires_native:
            required.append("native")
        if capability.supports_sandbox:
            required.append("sandbox")
        out[spec.operation] = {
            "mutating": spec.mutating,
            "effect_tier": spec.effect_tier,
            "required_capabilities": required,
            "side_effects": list(spec.side_effects),
            "supports_apply": spec.supports_apply,
            "supports_rollback": spec.supports_rollback,
            "cleanup": spec.action in {"stop", "rollback", "clear", "unpin", "gc"},
        }
    return out


def _plan_row_index(plan_data: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index plan rows by their exact ``plan_id`` (loop iterations included)."""
    rows: dict[str, dict[str, Any]] = {}
    if not plan_data:
        return rows
    for row in plan_data.get("steps") or ():
        plan_id = str(row.get("plan_id") or "")
        if plan_id:
            rows.setdefault(plan_id, row)
    return rows


def _attach_plan_effect(row: dict[str, Any], plan_row: dict[str, Any] | None) -> None:
    """Copy effect metadata only when the plan row maps unambiguously to execution.

    Loop/sleep/assert rows (``flow.*``) are intentionally excluded: a loop plan
    row is a container whose children may mutate, so attributing a single tier to
    the execution row would be fabricated. A failed plan yields no rows at all.
    """
    if not plan_row or row.get("skipped"):
        return
    op = str(row.get("op") or "")
    if not op or op.startswith("flow.") or op != str(plan_row.get("operation") or ""):
        return
    tier = plan_row.get("effect_tier")
    mutating = plan_row.get("mutating")
    if isinstance(tier, str) and tier and isinstance(mutating, bool):
        row["effect_tier"] = tier
        row["mutating"] = mutating


_PROBLEMS_MESSAGE_LIMIT = 5


def _problem_step_item(row: dict[str, Any]) -> dict[str, Any]:
    """Reduce one execution row to the compact failed-step shape."""
    item: dict[str, Any] = {
        "id": str(row.get("id") or ""),
        "operation": str(row.get("op") or row.get("operation") or "unknown"),
        "phase": row.get("phase"),
        "returncode": int(row.get("returncode") or 0),
        "error": row.get("error"),
    }
    if row.get("plan_error") is not None:
        item["plan_error"] = row["plan_error"]
    if row.get("compensation"):
        item["compensation"] = True
    if row.get("for_step") is not None:
        item["for_step"] = row["for_step"]
    return item


def _failed_step_items(*groups: Any) -> list[dict[str, Any]]:
    """Collect deduplicated failed execution rows; skipped/successful rows are dropped."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for group in groups:
        rows = list(group.values()) if isinstance(group, dict) else list(group or ())
        for row in rows:
            if not isinstance(row, dict) or row.get("ok", False) or row.get("skipped"):
                continue
            item = _problem_step_item(row)
            key = (item["id"], str(item["phase"] or ""), item["returncode"])
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
    return items


def _problems_payload(
    *,
    run_id: str,
    status: str,
    returncode: int,
    steps_total: int,
    executed_steps: int,
    failed_steps: list[dict[str, Any]],
    plan_error: str | None = None,
) -> dict[str, Any]:
    """Build the ``--problems-only`` data contract (successful payloads omitted)."""
    messages = [
        f"步骤 '{step['id']}' ({step['operation']}) 失败 [{step['phase'] or 'runtime'}]"
        f" rc={step['returncode']}: {step['error']}"
        for step in failed_steps
    ]
    data: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "ok": returncode == 0,
        "returncode": returncode,
        "steps_total": steps_total,
        "executed_steps": executed_steps,
        "failed_steps": failed_steps,
        "problems": {
            "total": len(failed_steps),
            "shown": min(len(messages), _PROBLEMS_MESSAGE_LIMIT),
            "messages": messages[:_PROBLEMS_MESSAGE_LIMIT],
        },
    }
    compensation_failures = [step for step in failed_steps if step.get("compensation")]
    if compensation_failures:
        data["compensation_failures"] = compensation_failures
    if plan_error is not None:
        data["plan_error"] = plan_error
    return data


def _problems_text(data: dict[str, Any]) -> str:
    """One summary line followed by failed-step lines only."""
    problems = data.get("problems") or {}
    summary = (
        f"flow status={data.get('status')} ok={data.get('ok')} "
        f"executed={data.get('executed_steps')}/{data.get('steps_total')} "
        f"problems={problems.get('total', 0)} run_id={data.get('run_id')}"
    )
    if data.get("plan_error"):
        summary += f" plan_error={data['plan_error']}"
    lines = [summary]
    for step in data.get("failed_steps") or ():
        line = (
            f"- {step.get('id')} ({step.get('operation')}) "
            f"phase={step.get('phase')} rc={step.get('returncode')}: {step.get('error')}"
        )
        if step.get("compensation"):
            line += f" [compensation for {step.get('for_step')}]"
        lines.append(line)
    return "\n".join(lines)


def flow_run(
    cfg: RuntimeConfig,
    *,
    spec_file: str | None = None,
    spec_json: str | None = None,
    name: str | None = None,
    vars_list: list[str] | None = None,
    verbose: bool = False,
    strict_plan: bool = False,
    stop_after: str | None = None,
    max_steps: int | None = None,
    problems_only: bool = False,
) -> CommandResult:
    """Execute an arbitrary user-defined sequence of vision_cli steps in-process.

    A static plan (``plan_flow_spec``) is produced before any handler runs.
    ``strict_plan`` turns planning failures into ``ValidationError``; the default
    keeps the historical behavior of executing and reporting ``plan_error``.
    ``stop_after`` pauses after the named top-level step and ``max_steps`` caps
    executed steps; both still run the ``finally`` block.  Declared ``compensate``
    blocks run only when a main step fails, in reverse order for the steps that
    completed successfully, before ``on_error`` and ``finally``.  ``problems_only``
    keeps the envelope unchanged while replacing ``data``/text with a compact
    failure-only summary that omits successful step payloads.
    """
    from .. import cli as cli_mod
    from .. import history_store as hs

    if max_steps is not None and (isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps <= 0):
        raise UsageError("max_steps 必须是正整数")
    if stop_after is not None and (not isinstance(stop_after, str) or not stop_after.strip()):
        raise UsageError("stop_after 必须是非空步骤 id")

    spec, source_label = _load_spec(cfg, spec_file=spec_file, spec_json=spec_json, name=name)
    _validate_spec_structure(spec)

    vars_map: dict[str, Any] = dict(spec.get("vars") or {})
    vars_map.update(_parse_var_overrides(vars_list))
    stop_on_error = bool(spec.get("stop_on_error", True))
    ctx: dict[str, Any] = {"vars": vars_map, "steps": {}}

    parser = cli_mod.build_parser()
    run_id = uuid.uuid4().hex
    trace_id = hs.new_trace_id()
    t_start = time.monotonic()

    step_ids = [str(step.get("id") or f"step_{idx + 1}").strip() for idx, step in enumerate(spec["steps"])]
    if stop_after is not None and stop_after.strip() not in step_ids:
        raise ValidationError(f"stop_after 指定的步骤不存在: {stop_after!r}")

    # Persist the run before the first handler executes so a crash or a pause can
    # always be inspected/resumed from <state_dir>/flow_runs/.
    run_store.create_run(
        cfg,
        run_id=run_id,
        source=source_label,
        vars_map=ctx["vars"],
        spec=spec,
        step_ids=step_ids,
        plan_summary=None,
        trace_id=trace_id,
        status=run_store.STATUS_RUNNING,
        next_step=step_ids[0] if step_ids else None,
    )
    # Internal cooperative-cancel polling context (never serialized).
    ctx["_flow_run_id"] = run_id
    ctx["_flow_cfg"] = cfg

    plan_data: dict[str, Any] | None = None
    plan_error: str | None = None
    try:
        plan_data = plan_flow_spec(
            spec,
            parser=parser,
            operations=_flow_operation_metadata(),
            vars_list=vars_list,
        )
    except Exception as exc:  # noqa: BLE001 - a plan failure must not block legacy runs
        if strict_plan:
            run_store.update_run(
                cfg, run_id,
                status=run_store.STATUS_FAILED,
                error=f"flow 静态执行计划校验失败: {exc}",
                returncode=ValidationError.returncode,
                next_step=None,
            )
            raise ValidationError(f"flow 静态执行计划校验失败: {exc}") from exc
        plan_error = f"{type(exc).__name__}: {exc}"

    plan_rows = _plan_row_index(plan_data)
    plan_summary: dict[str, Any] | None = None
    if plan_data is not None:
        plan_summary = {
            "steps_total": plan_data["steps_total"],
            "mutating": plan_data["mutating"],
            "required_capabilities": plan_data["required_capabilities"],
            "side_effect_summary": plan_data["side_effect_summary"],
            "warnings": plan_data["warnings"],
        }
    run_store.update_run(cfg, run_id, plan_summary=plan_summary, plan_error=plan_error)

    results: list[dict[str, Any]] = []
    result_rows: dict[str, Any] = {}
    step_results: dict[str, Any] = {}
    first_fail: dict[str, Any] | None = None
    completed_steps: list[str] = []
    executed_count = 0
    paused = False
    pause_reason: str | None = None
    cancelled = False
    cancelled_step: str | None = None
    next_step: str | None = None
    on_error_executed = False
    finally_executed = False

    for idx, step in enumerate(spec["steps"]):
        step_id = step_ids[idx]
        if paused or cancelled:
            skipped_reason = pause_reason if paused else "cancelled"
            skipped_row = {
                "id": step_id,
                "op": "skipped",
                "ok": True,
                "returncode": 0,
                "skipped": True,
                "duration_ms": 0.0,
                "reason": skipped_reason,
            }
            results.append(skipped_row)
            ctx["steps"][step_id] = {
                "id": step_id,
                "op": "skipped",
                "ok": True,
                "returncode": 0,
                "phase": "ok",
                "skipped": True,
                "data": {},
                "error": None,
            }
            continue

        try:
            row = _execute_step(
                cfg, parser, step, f"step_{idx + 1}", ctx,
                verbose=verbose, trace_id=trace_id,
            )
        except _FlowCancelled as exc:
            cancelled = True
            cancelled_step = step_id
            row = {
                "id": step_id,
                "op": "flow.cancelled",
                "ok": False,
                "returncode": 130,
                "phase": "cancelled",
                "cancelled": True,
                "error": f"flow 已取消（{exc.where}）",
                "duration_ms": 0.0,
            }
            ctx["steps"][step_id] = {**row, "data": {}}
        _attach_plan_effect(row, plan_rows.get(f"steps/{idx + 1}:{step_id}"))
        results.append(row)
        if not row.get("skipped") and not row.get("cancelled"):
            completed_steps.append(step_id)
            executed_count += 1
        elif not row.get("skipped"):
            executed_count += 1
        if row.get("cancelled"):
            cancelled = True
            if cancelled_step is None:
                cancelled_step = step_id
        if not row["ok"] and not row.get("cancelled") and first_fail is None:
            first_fail = row

        stop_now = bool(
            not row["ok"]
            and not row.get("cancelled")
            and stop_on_error
            and not bool(step.get("continue_on_error", False))
        )
        if not stop_now and not cancelled:
            if stop_after is not None and step_id == stop_after.strip():
                paused = True
                pause_reason = "stop_after"
            elif max_steps is not None and executed_count >= max_steps:
                paused = True
                pause_reason = "max_steps"
            if paused:
                next_step = step_ids[idx + 1] if idx + 1 < len(step_ids) else None

        step_ctx = ctx["steps"].get(step_id)
        if isinstance(step_ctx, dict):
            step_results[step_id] = {**step_ctx, "duration_ms": row.get("duration_ms", 0.0)}
        result_rows[step_id] = dict(row)
        run_store.update_run(
            cfg,
            run_id,
            status=run_store.STATUS_PAUSED if paused else run_store.STATUS_RUNNING,
            vars=dict(ctx["vars"]),
            step_results=step_results,
            result_rows=result_rows,
            completed_steps=list(completed_steps),
            next_step=(
                None if cancelled
                else next_step if paused
                else (step_ids[idx + 1] if idx + 1 < len(step_ids) else None)
            ),
            pause_reason=pause_reason,
            first_fail=first_fail,
            mutating_count=int(ctx.get("mutating_count", 0)),
            projects=sorted(ctx.get("projects") or ()),
        )
        if stop_now:
            break

    # Compensation runs only after a main-step failure, before legacy on_error
    # and finally hooks. Successful steps are compensated in reverse order.
    compensation_results: list[dict[str, Any]] = []
    compensation_errors: list[dict[str, Any]] = []
    compensation_executed = False
    if first_fail is not None:
        compensation_plan = _compensation_plan_from_results(spec["steps"], step_ids, ctx["steps"])
        if compensation_plan:
            # Cleanup must complete even if a cancel arrived mid-failure.
            with progress_channel.suspend_control(), _ignore_external_cancel(ctx):
                compensation_results, compensation_errors = _execute_compensations(
                    cfg, parser, compensation_plan, ctx,
                    verbose=verbose, trace_id=trace_id,
                    stop_on_error=bool(spec.get("compensation_stop_on_error", False)),
                )
            compensation_executed = True

    on_error_results: list[dict[str, Any]] = []
    if first_fail is not None and spec.get("on_error"):
        with progress_channel.suspend_control(), _ignore_external_cancel(ctx):
            for idx, step in enumerate(spec["on_error"]):
                err_row = _execute_step(cfg, parser, step, f"on_error_{idx + 1}", ctx, verbose=verbose, trace_id=trace_id)
                _attach_plan_effect(err_row, plan_rows.get(f"on_error/{idx + 1}:{err_row.get('id')}"))
                on_error_results.append(err_row)
        on_error_executed = True

    finally_results: list[dict[str, Any]] = []
    if spec.get("finally"):
        # Declared cleanup runs after cancellation too (cleanup semantics);
        # control is suspended so it is not immediately re-cancelled.
        with progress_channel.suspend_control(), _ignore_external_cancel(ctx):
            for idx, step in enumerate(spec["finally"]):
                fin_row = _execute_step(cfg, parser, step, f"finally_{idx + 1}", ctx, verbose=verbose, trace_id=trace_id)
                _attach_plan_effect(fin_row, plan_rows.get(f"finally/{idx + 1}:{fin_row.get('id')}"))
                finally_results.append(fin_row)
                if not fin_row["ok"] and first_fail is None:
                    first_fail = fin_row
        finally_executed = True

    skipped_count = sum(1 for r in results if r.get("skipped"))
    failed_count = (
        sum(1 for r in results if not r["ok"] and not r.get("cancelled"))
        + sum(1 for r in finally_results if not r["ok"])
    )
    executed_count = sum(1 for r in results if not r.get("skipped"))
    total_ms = round((time.monotonic() - t_start) * 1000.0, 2)

    final_status = (
        run_store.STATUS_CANCELLED if cancelled
        else run_store.STATUS_FAILED if first_fail is not None
        else run_store.STATUS_PAUSED if paused
        else run_store.STATUS_COMPLETED
    )
    final_error = (
        "flow 已取消"
        if cancelled
        else f"步骤 '{first_fail['id']}' ({first_fail['op']}) 失败: {first_fail.get('error')}"
        if first_fail is not None else None
    )
    store_fields: dict[str, Any] = {
        "status": final_status,
        "vars": dict(ctx["vars"]),
        "step_results": step_results,
        "result_rows": result_rows,
        "completed_steps": list(completed_steps),
        "next_step": None if cancelled or not paused else next_step,
        "pause_reason": pause_reason,
        "plan_summary": plan_summary,
        "plan_error": plan_error,
        "finally_executed": finally_executed,
        "on_error_executed": on_error_executed,
        "on_error_results": on_error_results,
        "finally_results": finally_results,
        "first_fail": first_fail,
        "cancelled": cancelled,
        "cancelled_step": cancelled_step,
        "mutating_count": int(ctx.get("mutating_count", 0)),
        "projects": sorted(ctx.get("projects") or ()),
        "returncode": (
            130 if cancelled
            else int(first_fail.get("returncode") or 1) if first_fail is not None else 0
        ),
        "error": final_error,
    }
    if compensation_executed:
        store_fields.update({
            "compensation_executed": True,
            "compensation_results": compensation_results,
            "compensation_errors": compensation_errors,
        })
    stored_record = run_store.update_run(cfg, run_id, **store_fields)

    out_data: dict[str, Any] = {
        "run_id": run_id,
        "trace_id": trace_id,
        "source": source_label,
        "steps_total": len(spec["steps"]),
        "steps_executed": executed_count,
        "steps_skipped": skipped_count,
        "steps_failed": failed_count,
        "steps_mutating": int(ctx.get("mutating_count", 0)),
        "duration_ms": total_ms,
        "plan_summary": plan_summary,
        "results": results,
        "run_status": stored_record.get("status", final_status),
    }
    if plan_error is not None:
        out_data["plan_error"] = plan_error
    touched_projects = sorted(ctx.get("projects") or ())
    if len(touched_projects) == 1:
        out_data["project"] = touched_projects[0]
    if on_error_results:
        out_data["on_error_results"] = on_error_results
    if finally_results:
        out_data["finally_results"] = finally_results
    if compensation_executed:
        out_data["compensation_executed"] = True
        out_data["compensation_results"] = compensation_results
        out_data["compensation_errors"] = compensation_errors
        out_data["compensation_failed"] = len(compensation_errors)
    if paused:
        out_data["paused"] = True
        out_data["pause_reason"] = pause_reason
        out_data["next_step"] = next_step
        out_data["completed_steps"] = completed_steps
    if cancelled:
        out_data["cancelled"] = True
        out_data["cancelled_step"] = cancelled_step
        out_data["completed_steps"] = completed_steps

    if problems_only:
        # Keep the envelope (returncode/phase/error) intact; only ``data`` and the
        # human text are compacted. Successful step payloads are never included.
        out_data = _problems_payload(
            run_id=run_id,
            status=str(out_data.get("run_status", final_status)),
            returncode=(
                130 if cancelled
                else int(first_fail.get("returncode") or 1) if first_fail is not None else 0
            ),
            steps_total=len(spec["steps"]),
            executed_steps=executed_count,
            failed_steps=_failed_step_items(results, on_error_results, finally_results, compensation_results),
            plan_error=plan_error,
        )

    if cancelled:
        return CommandResult(
            data=out_data,
            text=(
                _problems_text(out_data) if problems_only
                else f"flow 已取消于步骤 {cancelled_step}: 已执行 {executed_count}/{len(spec['steps'])} 步 ({total_ms} ms)"
            ),
            returncode=130,
            phase="cancelled",
            error="flow 已取消",
        )

    if first_fail is not None:
        return CommandResult(
            data=out_data,
            text=(
                _problems_text(out_data) if problems_only
                else f"flow 失败于步骤 {first_fail['id']} ({first_fail['op']}): {first_fail.get('error')}"
            ),
            returncode=int(first_fail.get("returncode") or 1),
            phase=str(first_fail.get("phase") or "runtime"),
            error=f"步骤 '{first_fail['id']}' ({first_fail['op']}) 失败: {first_fail.get('error')}",
        )

    if paused:
        reason_text = f"达到 max_steps={max_steps}" if pause_reason == "max_steps" else f"停在步骤 {stop_after!r}"
        return CommandResult(
            data=out_data,
            text=(
                _problems_text(out_data) if problems_only
                else f"flow 已暂停（{reason_text}）: 已执行 {executed_count}/{len(spec['steps'])} 步 ({total_ms} ms)"
            ),
        )

    return CommandResult(
        data=out_data,
        text=(
            _problems_text(out_data) if problems_only
            else f"flow 执行完成: {executed_count}/{len(spec['steps'])} 步通过 ({total_ms} ms)"
        ),
    )


def _inspect_problems_payload(record: dict[str, Any]) -> dict[str, Any]:
    """Compact a persisted run record down to failures and a short summary."""
    result_rows = record.get("result_rows")
    step_results = record.get("step_results")
    rows: list[Any] = []
    if isinstance(result_rows, dict) and result_rows:
        rows.extend(result_rows.values())
    elif isinstance(step_results, dict):
        rows.extend(step_results.values())
    for key in ("on_error_results", "finally_results", "compensation_results"):
        values = record.get(key)
        if isinstance(values, list):
            rows.extend(values)
    first_fail = record.get("first_fail") if isinstance(record.get("first_fail"), dict) else None
    if first_fail is not None:
        rows.append(first_fail)
    failed_steps = _failed_step_items(rows)
    if first_fail is not None:
        returncode = int(first_fail.get("returncode") or 1)
    elif failed_steps:
        returncode = int(failed_steps[0]["returncode"] or 1)
    else:
        returncode = 0
    completed = record.get("completed_steps")
    executed_steps = (
        len(completed) if isinstance(completed, list)
        else sum(1 for row in rows if isinstance(row, dict) and not row.get("skipped"))
    )
    return _problems_payload(
        run_id=str(record.get("run_id") or ""),
        status=str(record.get("status") or "unknown"),
        returncode=returncode,
        steps_total=len(record.get("step_ids") or []),
        executed_steps=executed_steps,
        failed_steps=failed_steps,
        plan_error=record.get("plan_error"),
    )


def flow_inspect(cfg: RuntimeConfig, run_id: str, *, problems_only: bool = False) -> CommandResult:
    """Read and return one persisted ``flow run`` record.

    A missing record is a usage error; a corrupt record raises a structured
    validation error and is never repaired/replaced.  ``problems_only`` returns
    the compact failure summary instead of the full record.
    """
    record = run_store.read_run(cfg, run_id)
    if problems_only:
        data = _inspect_problems_payload(record)
        return CommandResult(data=data, text=_problems_text(data))
    status = str(record.get("status") or "unknown")
    completed = record.get("completed_steps") or []
    total = len(record.get("step_ids") or [])
    next_step = record.get("next_step")
    text = (
        f"flow run {record.get('run_id')}: status={status} "
        f"completed={len(completed) if isinstance(completed, list) else '?'}/{total}"
    )
    if next_step:
        text += f" next_step={next_step}"
    pause_reason = record.get("pause_reason")
    if pause_reason:
        text += f" pause_reason={pause_reason}"
    return CommandResult(data=record, text=text)


def _row_from_step_result(step_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct an execution row for a legacy/missing ``result_rows`` entry."""
    row: dict[str, Any] = {
        "id": str(result.get("id") or step_id),
        "op": str(result.get("op") or "unknown"),
        "ok": bool(result.get("ok", False)),
        "returncode": int(result.get("returncode") or 0),
        "duration_ms": float(result.get("duration_ms") or 0.0),
    }
    if result.get("skipped"):
        row["skipped"] = True
    if not row["ok"]:
        if result.get("phase"):
            row["phase"] = result["phase"]
        row["error"] = result.get("error")
    if result.get("data"):
        row["data"] = result["data"]
    return row


def flow_resume(cfg: RuntimeConfig, run_id: str, *, verbose: bool = False) -> CommandResult:
    """Continue a ``paused`` run from ``next_step`` without re-running completed steps.

    Previous step results/vars are reconstructed from the persisted record so
    later steps can still reference them.  ``on_error``/``finally`` run with the
    original semantics once; a ``finally`` block already executed before the
    pause is never executed a second time.  If resume discovers a failure,
    declared ``compensate`` blocks run once in reverse order before
    ``on_error``/``finally``.
    """
    from .. import cli as cli_mod
    from .. import history_store as hs

    record = run_store.read_run(cfg, run_id)
    status = str(record.get("status") or "")
    if status != run_store.STATUS_PAUSED:
        raise UsageError(f"flow run {run_id} 状态为 {status or 'unknown'}，仅 paused 状态可 resume")
    spec = record.get("spec")
    if not isinstance(spec, dict):
        raise ValidationError(f"flow run {run_id} 缺少可恢复的 flow spec，无法 resume")
    _validate_spec_structure(spec)

    step_ids = [str(step.get("id") or f"step_{idx + 1}").strip() for idx, step in enumerate(spec["steps"])]
    stored_next = record.get("next_step")
    if stored_next is None:
        start_index = len(step_ids)
    else:
        stored_next = str(stored_next)
        if stored_next not in step_ids:
            raise ValidationError(f"flow run {run_id} 的 next_step 不在 flow spec 中: {stored_next!r}")
        start_index = step_ids.index(stored_next)

    completed_set = {str(sid) for sid in record.get("completed_steps") or []}
    if stored_next is not None and stored_next in completed_set:
        raise ValidationError(f"flow run {run_id} 的 next_step 已标记完成，拒绝重复执行: {stored_next!r}")
    completed_after = [sid for sid in step_ids[start_index:] if sid in completed_set]
    if completed_after:
        raise ValidationError(
            f"flow run {run_id} 的 completed_steps 与 next_step 不一致（已完成但位于待执行区间）: {completed_after}"
        )
    completed_steps = [sid for sid in step_ids if sid in completed_set]

    stored_steps = record.get("step_results") or {}
    if not isinstance(stored_steps, dict):
        raise ValidationError(f"flow run {run_id} 的 step_results 格式非法，无法 resume")
    step_results: dict[str, Any] = {
        str(k): dict(v) for k, v in stored_steps.items() if isinstance(v, dict)
    }
    ctx: dict[str, Any] = {
        "vars": dict(record.get("vars") or {}),
        "steps": {key: dict(value) for key, value in step_results.items()},
    }
    ctx["mutating_count"] = int(record.get("mutating_count") or 0)
    ctx["projects"] = {str(p) for p in record.get("projects") or () if str(p)}

    stored_rows = record.get("result_rows") or {}
    if not isinstance(stored_rows, dict):
        stored_rows = {}
    result_rows: dict[str, Any] = {
        str(k): dict(v) for k, v in stored_rows.items() if isinstance(v, dict)
    }
    results: list[dict[str, Any]] = []
    for sid in step_ids[:start_index]:
        prior = result_rows.get(sid)
        if isinstance(prior, dict):
            results.append(dict(prior))
        elif sid in step_results:
            results.append(_row_from_step_result(sid, step_results[sid]))

    parser = cli_mod.build_parser()
    trace_id = str(record.get("trace_id") or hs.new_trace_id())
    t_start = time.monotonic()
    first_fail = record.get("first_fail") if isinstance(record.get("first_fail"), dict) else None
    on_error_executed = bool(record.get("on_error_executed"))
    finally_executed = bool(record.get("finally_executed"))
    on_error_results = list(record.get("on_error_results") or ()) if isinstance(record.get("on_error_results"), list) else []
    finally_results = list(record.get("finally_results") or ()) if isinstance(record.get("finally_results"), list) else []
    compensation_executed = bool(record.get("compensation_executed"))
    compensation_results = (
        list(record.get("compensation_results") or ())
        if isinstance(record.get("compensation_results"), list) else []
    )
    compensation_errors = (
        list(record.get("compensation_errors") or ())
        if isinstance(record.get("compensation_errors"), list) else []
    )

    plan_data: dict[str, Any] | None = None
    try:
        plan_data = plan_flow_spec(spec, parser=parser, operations=_flow_operation_metadata())
    except Exception:  # noqa: BLE001 - planning is advisory for resume
        plan_data = None
    plan_rows = _plan_row_index(plan_data)
    plan_summary = record.get("plan_summary")
    if plan_data is not None:
        plan_summary = {
            "steps_total": plan_data["steps_total"],
            "mutating": plan_data["mutating"],
            "required_capabilities": plan_data["required_capabilities"],
            "side_effect_summary": plan_data["side_effect_summary"],
            "warnings": plan_data["warnings"],
        }

    stop_on_error = bool(spec.get("stop_on_error", True))
    for idx in range(start_index, len(step_ids)):
        step = spec["steps"][idx]
        step_id = step_ids[idx]
        row = _execute_step(cfg, parser, step, f"step_{idx + 1}", ctx, verbose=verbose, trace_id=trace_id)
        _attach_plan_effect(row, plan_rows.get(f"steps/{idx + 1}:{step_id}"))
        results.append(row)
        if not row.get("skipped"):
            if step_id not in completed_set:
                completed_steps.append(step_id)
                completed_set.add(step_id)
        if not row["ok"] and first_fail is None:
            first_fail = row

        step_ctx = ctx["steps"].get(step_id)
        if isinstance(step_ctx, dict):
            step_results[step_id] = {**step_ctx, "duration_ms": row.get("duration_ms", 0.0)}
        result_rows[step_id] = dict(row)
        run_store.update_run(
            cfg,
            run_id,
            status=run_store.STATUS_RUNNING,
            vars=dict(ctx["vars"]),
            step_results=step_results,
            result_rows=result_rows,
            completed_steps=list(completed_steps),
            next_step=step_ids[idx + 1] if idx + 1 < len(step_ids) else None,
            first_fail=first_fail,
            mutating_count=int(ctx.get("mutating_count", 0)),
            projects=sorted(ctx.get("projects") or ()),
        )
        if not row["ok"] and stop_on_error and not bool(step.get("continue_on_error", False)):
            break

    if first_fail is not None and not compensation_executed:
        compensation_plan = _compensation_plan_from_results(spec["steps"], step_ids, step_results)
        if compensation_plan:
            compensation_results, compensation_errors = _execute_compensations(
                cfg, parser, compensation_plan, ctx,
                verbose=verbose, trace_id=trace_id,
                stop_on_error=bool(spec.get("compensation_stop_on_error", False)),
            )
            compensation_executed = True
            run_store.update_run(
                cfg, run_id,
                compensation_executed=True,
                compensation_results=compensation_results,
                compensation_errors=compensation_errors,
            )

    if first_fail is not None and spec.get("on_error") and not on_error_executed:
        on_error_results = []
        for idx, step in enumerate(spec["on_error"]):
            err_row = _execute_step(cfg, parser, step, f"on_error_{idx + 1}", ctx, verbose=verbose, trace_id=trace_id)
            _attach_plan_effect(err_row, plan_rows.get(f"on_error/{idx + 1}:{err_row.get('id')}"))
            on_error_results.append(err_row)
        on_error_executed = True
        run_store.update_run(
            cfg, run_id,
            on_error_executed=True,
            on_error_results=on_error_results,
            first_fail=first_fail,
        )

    if spec.get("finally") and not finally_executed:
        finally_results = []
        for idx, step in enumerate(spec["finally"]):
            fin_row = _execute_step(cfg, parser, step, f"finally_{idx + 1}", ctx, verbose=verbose, trace_id=trace_id)
            _attach_plan_effect(fin_row, plan_rows.get(f"finally/{idx + 1}:{fin_row.get('id')}"))
            finally_results.append(fin_row)
            if not fin_row["ok"] and first_fail is None:
                first_fail = fin_row
        finally_executed = True

    skipped_count = sum(1 for r in results if r.get("skipped"))
    failed_count = sum(1 for r in results if not r["ok"]) + sum(1 for r in finally_results if not r["ok"])
    executed_count = sum(1 for r in results if not r.get("skipped"))
    total_ms = round((time.monotonic() - t_start) * 1000.0, 2)
    final_status = run_store.STATUS_FAILED if first_fail is not None else run_store.STATUS_COMPLETED
    final_error = (
        f"步骤 '{first_fail['id']}' ({first_fail['op']}) 失败: {first_fail.get('error')}"
        if first_fail is not None else None
    )
    store_fields: dict[str, Any] = {
        "status": final_status,
        "vars": dict(ctx["vars"]),
        "step_results": step_results,
        "result_rows": result_rows,
        "completed_steps": list(completed_steps),
        "next_step": None,
        "pause_reason": None,
        "plan_summary": plan_summary,
        "finally_executed": finally_executed,
        "on_error_executed": on_error_executed,
        "on_error_results": on_error_results,
        "finally_results": finally_results,
        "first_fail": first_fail,
        "mutating_count": int(ctx.get("mutating_count", 0)),
        "projects": sorted(ctx.get("projects") or ()),
        "returncode": int(first_fail.get("returncode") or 1) if first_fail is not None else 0,
        "error": final_error,
    }
    if compensation_executed:
        store_fields.update({
            "compensation_executed": True,
            "compensation_results": compensation_results,
            "compensation_errors": compensation_errors,
        })
    stored_record = run_store.update_run(cfg, run_id, **store_fields)

    out_data: dict[str, Any] = {
        "run_id": run_id,
        "trace_id": trace_id,
        "source": str(record.get("source") or ""),
        "steps_total": len(step_ids),
        "steps_executed": executed_count,
        "steps_skipped": skipped_count,
        "steps_failed": failed_count,
        "steps_mutating": int(ctx.get("mutating_count", 0)),
        "duration_ms": total_ms,
        "plan_summary": plan_summary,
        "results": results,
        "resumed": True,
        "resumed_from": stored_next,
        "run_status": stored_record.get("status", final_status),
    }
    touched_projects = sorted(ctx.get("projects") or ())
    if len(touched_projects) == 1:
        out_data["project"] = touched_projects[0]
    if on_error_results:
        out_data["on_error_results"] = on_error_results
    if finally_results:
        out_data["finally_results"] = finally_results
    if compensation_executed:
        out_data["compensation_executed"] = True
        out_data["compensation_results"] = compensation_results
        out_data["compensation_errors"] = compensation_errors
        out_data["compensation_failed"] = len(compensation_errors)

    if first_fail is not None:
        return CommandResult(
            data=out_data,
            text=f"flow 恢复后失败于步骤 {first_fail['id']} ({first_fail['op']}): {first_fail.get('error')}",
            returncode=int(first_fail.get("returncode") or 1),
            phase=str(first_fail.get("phase") or "runtime"),
            error=final_error,
        )
    return CommandResult(
        data=out_data,
        text=(
            f"flow run {run_id} 已恢复完成: "
            f"执行 {executed_count}/{len(step_ids)} 步 ({total_ms} ms)"
        ),
    )


def flow_cancel(cfg: RuntimeConfig, run_id: str) -> CommandResult:
    """Mark a non-terminal run as ``cancelled``.

    A ``flow run`` in another process polls this record at safe boundaries and
    stops scheduling further steps; it never kills the process mid-operation.
    Cancelling an already-cancelled run is idempotent; completed/failed runs are
    terminal and cannot be cancelled.
    """
    record = run_store.read_run(cfg, run_id)
    rid = str(record.get("run_id") or run_id)
    status = str(record.get("status") or "")
    if status == run_store.STATUS_CANCELLED:
        return CommandResult(
            data={
                "run_id": rid,
                "status": status,
                "previous_status": status,
                "cancelled": False,
                "already_cancelled": True,
                "process_stopped": False,
                "cooperative": True,
            },
            text=f"flow run {rid} 已经是 cancelled（幂等；运行中进程会在安全边界停止调度）",
        )
    if status in run_store.TERMINAL_STATUSES:
        raise UsageError(f"flow run {rid} 已处于终态 {status}，不能取消")
    # The sidecar marker makes cancel win over a concurrent stale update from
    # the executor (read-modify-write on the JSON record is not atomic).
    run_store.request_cancel(cfg, rid)
    try:
        updated = run_store.update_run(cfg, rid, status=run_store.STATUS_CANCELLED)
    except Exception:
        run_store.cancel_marker_path(cfg, rid).unlink(missing_ok=True)
        raise
    return CommandResult(
        data={
            "run_id": rid,
            "status": updated.get("status", run_store.STATUS_CANCELLED),
            "previous_status": status,
            "cancelled": True,
            "already_cancelled": False,
            "process_stopped": False,
            "cooperative": True,
            "note": "运行中的 flow 会在下一个安全边界停止调度，但不会强制终止当前步骤",
        },
        text=f"已将 flow run {rid} 标记为 cancelled（运行中进程将在安全边界协作停止）",
    )


def flow_runs(cfg: RuntimeConfig, limit: int = 20) -> CommandResult:
    """List recent persisted ``flow run`` summaries, newest first."""
    rows = run_store.list_run_summaries(cfg, limit=limit)
    lines = [
        f"{str(row.get('run_id')):34s} {str(row.get('status') or '?'):10s} "
        f"steps={row.get('steps_completed', '?')}/{row.get('steps_total', '?')} "
        f"updated={row.get('updated_at') or ''}"
        for row in rows
    ]
    return CommandResult(
        data={
            "runs_dir": str(run_store.runs_dir(cfg)),
            "count": len(rows),
            "runs": rows,
        },
        text="\n".join(lines) or "(暂无 flow run 记录)",
    )


def flow_save(
    cfg: RuntimeConfig,
    name: str,
    *,
    spec_file: str | None = None,
    spec_json: str | None = None,
    overwrite: bool = False,
    apply: bool = False,
) -> CommandResult:
    """Validate and save a reusable user-defined flow macro under state_dir/flows/."""
    norm = _normalize_flow_name(name)
    dst = _flow_path(cfg, norm)
    if dst.exists() and not overwrite:
        raise UsageError(f"flow 宏 '{norm}' 已存在: {dst}（如需覆盖请加 --overwrite）")
    spec, source_label = _load_spec(cfg, spec_file=spec_file, spec_json=spec_json)
    _validate_spec_structure(spec)
    spec_out = dict(spec)
    spec_out.setdefault("name", norm)

    applied = False
    if apply:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(spec_out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(dst)
        applied = True

    return CommandResult(
        data={
            "name": norm,
            "path": str(dst),
            "source": source_label,
            "steps_count": len(spec_out["steps"]),
            "applied": applied,
            "effect_tier": "applied_to_disk" if applied else "previewed",
            "persisted_to_disk": applied,
        },
        text=f"{'已保存' if applied else '预览保存'} flow 宏: {norm} -> {dst}",
    )


def flow_list(cfg: RuntimeConfig) -> CommandResult:
    """List saved flow macros in state_dir/flows/."""
    fdir = flows_dir(cfg)
    rows: list[dict[str, Any]] = []
    if fdir.is_dir():
        for path in sorted(fdir.glob("*.json")):
            item: dict[str, Any] = {"name": path.stem, "path": str(path)}
            try:
                parsed = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, dict):
                    item["description"] = str(parsed.get("description") or "")
                    item["steps_count"] = len(parsed.get("steps") or [])
                    item["vars"] = sorted((parsed.get("vars") or {}).keys()) if isinstance(parsed.get("vars"), dict) else []
            except (OSError, ValueError):
                item["invalid"] = True
            rows.append(item)
    lines = [
        f"{r['name']:24s} steps={r.get('steps_count', '?')} vars={','.join(r.get('vars') or [])}"
        for r in rows
    ]
    return CommandResult(data={"flows_dir": str(fdir), "count": len(rows), "flows": rows}, text="\n".join(lines) or "(暂无已保存 flow 宏)")


def flow_show(cfg: RuntimeConfig, name: str) -> CommandResult:
    """Show the full JSON spec of a saved flow macro."""
    p = _flow_path(cfg, name)
    if not p.is_file():
        raise UsageError(f"未找到 flow 宏 '{name}': {p}")
    try:
        parsed = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"读取 flow 宏失败: {exc}") from exc
    return CommandResult(
        data={"name": p.stem, "path": str(p), "spec": parsed},
        text=json.dumps(parsed, ensure_ascii=False, indent=2),
    )


def flow_delete(cfg: RuntimeConfig, name: str, *, apply: bool = False) -> CommandResult:
    """Delete a saved flow macro (preview by default, --apply to delete)."""
    norm = _normalize_flow_name(name)
    p = _flow_path(cfg, norm)
    if not p.is_file():
        raise UsageError(f"未找到 flow 宏 '{norm}': {p}")
    applied = False
    if apply:
        p.unlink()
        applied = True
    return CommandResult(
        data={
            "name": norm,
            "path": str(p),
            "applied": applied,
            "effect_tier": "applied_to_disk" if applied else "previewed",
            "persisted_to_disk": applied,
        },
        text=f"{'已删除' if applied else '预览删除'} flow 宏: {norm} ({p})",
    )
