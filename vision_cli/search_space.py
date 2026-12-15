"""Typed, conditional parameter-space schema for tuning and experiments.

This module is a library-only foundation for auto-tuning / live-tuning.  It
normalises two input shapes into one versioned schema:

* a **legacy** mapping ``{param: [values...]}`` (what ``algo auto-tune`` and
  ``algo live-tune`` accept today), and
* a **schema** ``{"params": {name: spec}, "conditions": [...]}`` where each spec
  is categorical, bool, int or float, optionally guarded by a ``when`` tree.

All values are exposed as strings for compatibility with the existing CLI, but
numeric and boolean values are validated by type.  No third-party dependency is
used and every operation is deterministic (no timestamps in fingerprints).

Design rules:

* Return plain ``dict`` / ``list`` objects; raise
  :class:`vision_cli.errors.UsageError` for malformed input and
  :class:`vision_cli.errors.ValidationError` for semantically invalid schemas.
* Conditions are evaluated against the *active* parameters of an assignment.
* ``when`` controls whether a parameter is active; top-level ``conditions`` are
  global constraints that a complete assignment must satisfy.
* Continuous float ranges are sampled; grid expansion approximates them with
  ``continuous_points`` evenly spaced inclusive values (default 10), or with an
  explicit ``points`` / ``grid_points`` count when the schema supplies one.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import random
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

from .errors import UsageError, ValidationError

SCHEMA_VERSION = 1
SCHEMA_KIND = "vision_search_space"
DEFAULT_MAX_GRID = 10_000
DEFAULT_CONTINUOUS_POINTS = 10
MAX_GENERATED_VALUES = 100_000

PARAM_TYPES: tuple[str, ...] = ("categorical", "bool", "int", "float")
CONDITION_OPS: tuple[str, ...] = (
    "==",
    "!=",
    "<",
    "<=",
    ">",
    ">=",
    "in",
    "not_in",
    "exists",
    "missing",
)
_NO_VALUE_OPS = frozenset({"exists", "missing"})
_COMPARISON_OPS = frozenset({"<", "<=", ">", ">="})
_MEMBERSHIP_OPS = frozenset({"in", "not_in"})

# Stable error codes surfaced in structured details.
E_SPACE_INVALID = "SPACE_INVALID"
E_SPACE_EMPTY = "SPACE_EMPTY"
E_SPACE_VERSION = "SPACE_VERSION_UNSUPPORTED"
E_PARAM_INVALID = "PARAM_INVALID"
E_PARAM_UNKNOWN = "PARAM_UNKNOWN"
E_PARAM_TYPE = "PARAM_TYPE_INVALID"
E_PARAM_RANGE = "PARAM_RANGE_INVALID"
E_PARAM_VALUE = "PARAM_VALUE_INVALID"
E_PARAM_MISSING = "PARAM_MISSING"
E_PARAM_INACTIVE = "PARAM_INACTIVE"
E_CONDITION_INVALID = "CONDITION_INVALID"
E_CONDITION_UNKNOWN_PARAM = "CONDITION_UNKNOWN_PARAM"
E_CONDITION_CYCLE = "CONDITION_CYCLE"
E_CONDITION_UNMET = "CONDITION_UNMET"
E_SPACE_TOO_LARGE = "SPACE_TOO_LARGE"
E_GRID_UNBOUNDED = "GRID_UNBOUNDED"

_MISSING = object()


# ---------------------------------------------------------------------------
# Scalar helpers
# ---------------------------------------------------------------------------


def value_to_string(value: Any) -> str:
    """Canonical string form used by the typed schema (bools -> true/false)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_float(value)
    return str(value)


def _format_float(value: float) -> str:
    if not math.isfinite(float(value)):
        raise UsageError(
            "数值必须为有限数字",
            code=E_PARAM_VALUE,
            details={"value": repr(value)},
        )
    number = float(value)
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    text = f"{number:.12g}"
    if text in ("-0", "-0.0"):
        text = "0"
    return text


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    number = _parse_float(value)
    if number is None or number != int(number):
        return None
    return int(number)


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return None


def _condition_value(value: Any) -> Any:
    """Canonical leaf value for conditions (bool/number/string/list)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _format_float(float(value))
    if isinstance(value, str):
        return value
    if value is None:
        return None
    return str(value)


def _loose_equal(left: Any, right: Any) -> bool:
    """Equality used by conditions: bool-ish, then numeric, then string."""
    left_bool = _parse_bool(left)
    right_bool = _parse_bool(right)
    if left_bool is not None and right_bool is not None:
        return left_bool == right_bool
    left_num = _parse_float(left)
    right_num = _parse_float(right)
    if left_num is not None and right_num is not None:
        return left_num == right_num
    return value_to_string(left) == value_to_string(right)


def _loose_compare(left: Any, right: Any, op: str) -> bool:
    left_num = _parse_float(left)
    right_num = _parse_float(right)
    if left_num is not None and right_num is not None:
        a, b = left_num, right_num
    else:
        a, b = value_to_string(left), value_to_string(right)
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    return False


# ---------------------------------------------------------------------------
# Condition normalisation / evaluation
# ---------------------------------------------------------------------------


def _normalize_condition(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise UsageError(
            "条件必须是对象",
            code=E_CONDITION_INVALID,
            details={"value_type": type(raw).__name__},
        )
    raw = {str(key): value for key, value in raw.items()}
    if "all" in raw:
        items = raw.get("all")
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
            raise UsageError("`all` 必须是非空条件列表", code=E_CONDITION_INVALID)
        return {"all": [_normalize_condition(item) for item in items]}
    if "any" in raw:
        items = raw.get("any")
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
            raise UsageError("`any` 必须是非空条件列表", code=E_CONDITION_INVALID)
        return {"any": [_normalize_condition(item) for item in items]}
    if "not" in raw:
        return {"not": _normalize_condition(raw.get("not"))}
    if "param" not in raw:
        raise UsageError(
            "条件必须包含 param/all/any/not",
            code=E_CONDITION_INVALID,
            details={"keys": sorted(raw)},
        )
    param = str(raw.get("param") or "").strip()
    if not param:
        raise UsageError("条件 param 不能为空", code=E_CONDITION_INVALID)
    op = str(raw.get("op") or "==")
    if op not in CONDITION_OPS:
        raise UsageError(
            f"未知条件运算符: {op}",
            code=E_CONDITION_INVALID,
            details={"param": param, "op": op, "allowed": list(CONDITION_OPS)},
        )
    if op in _NO_VALUE_OPS:
        return {"param": param, "op": op, "value": None}
    if "value" not in raw:
        raise UsageError(
            f"条件 `{param}` 缺少 value",
            code=E_CONDITION_INVALID,
            details={"param": param, "op": op},
        )
    value = raw.get("value")
    if op in _MEMBERSHIP_OPS:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            raise UsageError(
                f"条件 `{param}` 的 `{op}` 需要列表 value",
                code=E_CONDITION_INVALID,
                details={"param": param, "op": op},
            )
        return {
            "param": param,
            "op": op,
            "value": [_condition_value(item) for item in value],
        }
    return {"param": param, "op": op, "value": _condition_value(value)}


def _condition_refs(condition: Mapping[str, Any] | None) -> list[str]:
    if not condition:
        return []
    if "all" in condition:
        refs: list[str] = []
        for item in condition["all"]:
            refs.extend(_condition_refs(item))
        return refs
    if "any" in condition:
        refs = []
        for item in condition["any"]:
            refs.extend(_condition_refs(item))
        return refs
    if "not" in condition:
        return _condition_refs(condition["not"])
    param = condition.get("param")
    return [str(param)] if param else []


def condition_holds(condition: Mapping[str, Any] | None, params: Mapping[str, Any]) -> bool:
    """Evaluate a normalised condition tree against a parameter assignment."""
    if condition is None:
        return True
    if "all" in condition:
        return all(condition_holds(item, params) for item in condition["all"])
    if "any" in condition:
        return any(condition_holds(item, params) for item in condition["any"])
    if "not" in condition:
        return not condition_holds(condition["not"], params)
    param = str(condition.get("param") or "")
    op = str(condition.get("op") or "==")
    if op == "exists":
        return param in params and params.get(param) not in (None, "")
    if op == "missing":
        return param not in params or params.get(param) in (None, "")
    if param not in params:
        return False
    left = params.get(param)
    right = condition.get("value")
    if op == "==":
        return _loose_equal(left, right)
    if op == "!=":
        return not _loose_equal(left, right)
    if op in _COMPARISON_OPS:
        return _loose_compare(left, right, op)
    if op == "in":
        return any(_loose_equal(left, item) for item in (right or []))
    if op == "not_in":
        return all(not _loose_equal(left, item) for item in (right or []))
    return False


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def _normalize_top_conditions(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    items: Iterable[Any]
    if isinstance(raw, Mapping):
        items = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        items = list(raw)
    else:
        raise UsageError("conditions 必须是条件列表", code=E_CONDITION_INVALID)
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise UsageError(
                f"conditions[{index}] 必须是对象",
                code=E_CONDITION_INVALID,
                details={"index": index},
            )
        item = {str(key): value for key, value in item.items()}
        if "when" in item:
            tree_raw = item.get("when")
        else:
            tree_raw = item
        out.append(
            {
                "when": _normalize_condition(tree_raw),
                "name": str(item["name"]) if item.get("name") is not None else None,
                "description": (
                    str(item["description"])
                    if item.get("description") is not None
                    else None
                ),
            }
        )
    return out


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _legacy_values(raw: Any, param: str) -> list[str]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise UsageError(
            f"legacy 参数 `{param}` 的候选值必须是列表",
            code=E_PARAM_INVALID,
            details={"param": param, "value_type": type(raw).__name__},
        )
    values: list[str] = []
    for item in raw:
        text = str(item)
        if text.strip() == "":
            continue
        values.append(text)
    values = _dedupe(values)
    if not values:
        raise UsageError(
            f"参数 `{param}` 没有候选值",
            code=E_PARAM_INVALID,
            details={"param": param},
        )
    return values


def _infer_type(raw: Mapping[str, Any], param: str) -> str:
    declared = raw.get("type")
    if declared is not None:
        text = str(declared).strip().lower()
        if text not in PARAM_TYPES:
            raise UsageError(
                f"参数 `{param}` 的 type 非法: {declared}",
                code=E_PARAM_INVALID,
                details={"param": param, "type": declared, "allowed": list(PARAM_TYPES)},
            )
        return text
    if "values" in raw:
        values = raw.get("values")
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            if values and all(isinstance(item, bool) for item in values):
                return "bool"
        return "categorical"
    if "min" in raw or "max" in raw:
        low = raw.get("min")
        high = raw.get("max")
        step = raw.get("step")
        int_like = (
            _parse_int(low) is not None
            and _parse_int(high) is not None
            and (step is None or _parse_int(step) is not None)
        )
        return "int" if int_like else "float"
    raise UsageError(
        f"参数 `{param}` 无法推断类型（缺少 type/values/min/max）",
        code=E_PARAM_INVALID,
        details={"param": param},
    )


def _generate_int_values(minimum: int, maximum: int, step: int) -> list[str]:
    count = (maximum - minimum) // step + 1
    if count > MAX_GENERATED_VALUES:
        return []  # sentinel -> unbounded grid
    return [str(minimum + index * step) for index in range(max(0, count))]


def _generate_float_values(minimum: float, maximum: float, step: float) -> list[str]:
    if step <= 0:
        raise UsageError(
            "float step 必须大于 0",
            code=E_PARAM_RANGE,
        )
    span = maximum - minimum
    count = int(math.floor(span / step + 1e-9)) + 1
    if count > MAX_GENERATED_VALUES:
        return []
    values: list[str] = []
    seen: set[str] = set()
    for index in range(max(0, count)):
        number = minimum + index * step
        if number > maximum + 1e-9:
            break
        text = _format_float(number)
        if text not in seen:
            seen.add(text)
            values.append(text)
    return values


def _generate_points_values(
    kind: str, minimum: float | int, maximum: float | int, points: int
) -> list[str]:
    """Return ``points`` evenly spaced inclusive values (rounded/formatted).

    ``points=1`` collapses to the minimum.  Integer values are rounded to the
    nearest integer and duplicate results are removed, so a small integer range
    with many requested points may yield fewer distinct values.
    """
    if points < 1:
        raise UsageError(
            "points 必须是正整数",
            code=E_PARAM_RANGE,
            details={"points": points},
        )
    if points > MAX_GENERATED_VALUES:
        raise UsageError(
            f"points 不能超过 {MAX_GENERATED_VALUES}",
            code=E_PARAM_RANGE,
            details={"points": points},
        )
    if kind == "int":
        low = int(minimum)
        high = int(maximum)
        if points == 1:
            numbers = [float(low)]
        else:
            numbers = [
                low + (high - low) * index / (points - 1)
                for index in range(points)
            ]
        texts = [str(int(round(number))) for number in numbers]
    else:
        low_f = float(minimum)
        high_f = float(maximum)
        if points == 1:
            texts = [_format_float(low_f)]
        else:
            numbers = [
                low_f + (high_f - low_f) * index / (points - 1)
                for index in range(points)
            ]
            # Force exact inclusive endpoints regardless of float rounding.
            numbers[0] = low_f
            numbers[-1] = high_f
            texts = [_format_float(number) for number in numbers]
    return _dedupe(texts)


def _parse_points(raw: Mapping[str, Any], param: str) -> int | None:
    """Read ``points`` / its ``grid_points`` alias (both agree if present)."""
    has_points = raw.get("points") is not None
    has_alias = raw.get("grid_points") is not None
    if not has_points and not has_alias:
        return None
    candidates: list[int | None] = []
    if has_points:
        candidates.append(_parse_int(raw.get("points")))
    if has_alias:
        candidates.append(_parse_int(raw.get("grid_points")))
    if any(item is None for item in candidates):
        raise UsageError(
            f"参数 `{param}` 的 points/grid_points 必须是整数",
            code=E_PARAM_RANGE,
            details={"param": param},
        )
    points = candidates[0]
    for item in candidates[1:]:
        if item != points:
            raise UsageError(
                f"参数 `{param}` 的 points 与 grid_points 不一致",
                code=E_PARAM_INVALID,
                details={"param": param, "points": points, "grid_points": item},
            )
    assert points is not None
    if points < 1:
        raise UsageError(
            f"参数 `{param}` 的 points 必须是正整数",
            code=E_PARAM_RANGE,
            details={"param": param, "points": points},
        )
    if points > MAX_GENERATED_VALUES:
        raise UsageError(
            f"参数 `{param}` 的 points 不能超过 {MAX_GENERATED_VALUES}",
            code=E_PARAM_RANGE,
            details={"param": param, "points": points},
        )
    return points


def _parse_log_scale(raw: Mapping[str, Any], param: str) -> bool | None:
    """Parse the optional numeric ``log_scale`` hint (True/False/\"auto\")."""
    if raw.get("log_scale") is None:
        return None
    value = raw.get("log_scale")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in ("auto", ""):
            return None
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    raise UsageError(
        f"参数 `{param}` 的 log_scale 必须是布尔值或 \"auto\"",
        code=E_PARAM_INVALID,
        details={"param": param, "log_scale": repr(value)},
    )


def _normalize_param_spec(param: str, raw: Any) -> dict[str, Any]:
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, Mapping)):
        raw = {"type": "categorical", "values": list(raw)}
    if not isinstance(raw, Mapping):
        raise UsageError(
            f"参数 `{param}` 的 spec 必须是对象或值列表",
            code=E_PARAM_INVALID,
            details={"param": param, "value_type": type(raw).__name__},
        )
    raw = {str(key): value for key, value in raw.items()}
    allowed = {
        "type",
        "values",
        "min",
        "max",
        "step",
        "points",
        "grid_points",
        "log_scale",
        "default",
        "description",
        "unsafe",
        "locked",
        "when",
        # Derived by normalisation; accepted so normalisation is idempotent.
        "continuous",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise UsageError(
            f"参数 `{param}` 包含未知字段: {', '.join(unknown)}",
            code=E_PARAM_INVALID,
            details={"param": param, "unknown": unknown},
        )
    kind = _infer_type(raw, param)
    values: list[str] | None
    minimum: float | int | None = None
    maximum: float | int | None = None
    step: float | int | None = None
    continuous = False
    points_value: int | None = None
    log_scale_value: bool | None = None

    if kind in ("categorical", "bool"):
        if raw.get("points") is not None or raw.get("grid_points") is not None:
            raise UsageError(
                f"参数 `{param}` 的 points 仅适用于数值参数",
                code=E_PARAM_INVALID,
                details={"param": param},
            )
        if raw.get("log_scale") is not None:
            raise UsageError(
                f"参数 `{param}` 的 log_scale 仅适用于数值参数",
                code=E_PARAM_INVALID,
                details={"param": param},
            )
        raw_values = raw.get("values")
        if raw_values is None:
            if kind == "bool":
                raw_values = [True, False]
            else:
                raise UsageError(
                    f"categorical 参数 `{param}` 缺少 values",
                    code=E_PARAM_INVALID,
                    details={"param": param},
                )
        if isinstance(raw_values, (str, bytes)) or not isinstance(raw_values, Iterable):
            raise UsageError(
                f"参数 `{param}` 的 values 必须是列表",
                code=E_PARAM_INVALID,
                details={"param": param},
            )
        if kind == "bool":
            normalized: list[str] = []
            for item in raw_values:
                parsed = _parse_bool(item)
                if parsed is None:
                    raise UsageError(
                        f"bool 参数 `{param}` 包含非布尔值: {item!r}",
                        code=E_PARAM_VALUE,
                        details={"param": param, "value": repr(item)},
                    )
                normalized.append("true" if parsed else "false")
            values = _dedupe(normalized)
        else:
            normalized = []
            for item in raw_values:
                text = value_to_string(item)
                if text.strip() == "":
                    continue
                normalized.append(text)
            values = _dedupe(normalized)
        if not values:
            raise UsageError(
                f"参数 `{param}` 没有候选值",
                code=E_PARAM_INVALID,
                details={"param": param},
            )
        default = raw.get("default")
        if default is not None:
            if kind == "bool":
                parsed = _parse_bool(default)
                if parsed is None:
                    raise UsageError(
                        f"bool 参数 `{param}` 的 default 非法: {default!r}",
                        code=E_PARAM_VALUE,
                        details={"param": param},
                    )
                default = "true" if parsed else "false"
            else:
                default = value_to_string(default)
            if default not in values:
                raise UsageError(
                    f"参数 `{param}` 的 default 不在 values 中",
                    code=E_PARAM_VALUE,
                    details={"param": param, "default": default, "values": values},
                )
    else:
        points_value = _parse_points(raw, param)
        log_scale_value = _parse_log_scale(raw, param)
        has_range = "min" in raw or "max" in raw
        if has_range:
            if "min" not in raw or "max" not in raw:
                raise UsageError(
                    f"数值参数 `{param}` 必须同时提供 min 和 max",
                    code=E_PARAM_RANGE,
                    details={"param": param},
                )
            if points_value is not None and raw.get("step") is not None:
                raise UsageError(
                    f"参数 `{param}` 的 points 与 step 不能同时指定",
                    code=E_PARAM_INVALID,
                    details={"param": param, "points": points_value, "step": raw.get("step")},
                )
            if kind == "int":
                parsed_min = _parse_int(raw.get("min"))
                parsed_max = _parse_int(raw.get("max"))
                parsed_step = _parse_int(raw.get("step")) if raw.get("step") is not None else 1
                if parsed_min is None or parsed_max is None:
                    raise UsageError(
                        f"int 参数 `{param}` 的 min/max 必须是整数",
                        code=E_PARAM_RANGE,
                        details={"param": param},
                    )
                if parsed_step is None or parsed_step <= 0:
                    raise UsageError(
                        f"int 参数 `{param}` 的 step 必须是正整数",
                        code=E_PARAM_RANGE,
                        details={"param": param},
                    )
                if parsed_min > parsed_max:
                    raise UsageError(
                        f"参数 `{param}` 的 min 不能大于 max",
                        code=E_PARAM_RANGE,
                        details={"param": param, "min": parsed_min, "max": parsed_max},
                    )
                if points_value is not None:
                    minimum, maximum, step = parsed_min, parsed_max, None
                    values = _generate_points_values(
                        "int", parsed_min, parsed_max, points_value
                    )
                else:
                    minimum, maximum, step = parsed_min, parsed_max, parsed_step
                    generated = _generate_int_values(parsed_min, parsed_max, parsed_step)
                    values = generated or None
            else:
                parsed_min = _parse_float(raw.get("min"))
                parsed_max = _parse_float(raw.get("max"))
                parsed_step = (
                    _parse_float(raw.get("step")) if raw.get("step") is not None else None
                )
                if parsed_min is None or parsed_max is None:
                    raise UsageError(
                        f"float 参数 `{param}` 的 min/max 必须是数字",
                        code=E_PARAM_RANGE,
                        details={"param": param},
                    )
                if parsed_step is not None and parsed_step <= 0:
                    raise UsageError(
                        f"float 参数 `{param}` 的 step 必须大于 0",
                        code=E_PARAM_RANGE,
                        details={"param": param},
                    )
                if parsed_min > parsed_max:
                    raise UsageError(
                        f"参数 `{param}` 的 min 不能大于 max",
                        code=E_PARAM_RANGE,
                        details={"param": param, "min": parsed_min, "max": parsed_max},
                    )
                if points_value is not None:
                    minimum, maximum, step = parsed_min, parsed_max, None
                    values = _generate_points_values(
                        "float", parsed_min, parsed_max, points_value
                    )
                elif parsed_step is None:
                    minimum, maximum, step = parsed_min, parsed_max, None
                    continuous = True
                    values = None
                else:
                    minimum, maximum, step = parsed_min, parsed_max, parsed_step
                    generated = _generate_float_values(
                        parsed_min, parsed_max, parsed_step
                    )
                    values = generated or None
        elif "values" in raw:
            if points_value is not None:
                raise UsageError(
                    f"参数 `{param}` 的 points 需要同时提供 min/max",
                    code=E_PARAM_INVALID,
                    details={"param": param, "points": points_value},
                )
            raw_values = raw.get("values")
            if isinstance(raw_values, (str, bytes)) or not isinstance(
                raw_values, Iterable
            ):
                raise UsageError(
                    f"参数 `{param}` 的 values 必须是列表",
                    code=E_PARAM_INVALID,
                    details={"param": param},
                )
            normalized = []
            for item in raw_values:
                if kind == "int":
                    parsed = _parse_int(item)
                    if parsed is None:
                        raise UsageError(
                            f"int 参数 `{param}` 包含非整数值: {item!r}",
                            code=E_PARAM_VALUE,
                            details={"param": param, "value": repr(item)},
                        )
                    normalized.append(str(parsed))
                else:
                    parsed = _parse_float(item)
                    if parsed is None:
                        raise UsageError(
                            f"float 参数 `{param}` 包含非数字值: {item!r}",
                            code=E_PARAM_VALUE,
                            details={"param": param, "value": repr(item)},
                        )
                    normalized.append(_format_float(parsed))
            values = _dedupe(normalized)
            if not values:
                raise UsageError(
                    f"参数 `{param}` 没有候选值",
                    code=E_PARAM_INVALID,
                    details={"param": param},
                )
        else:
            raise UsageError(
                f"数值参数 `{param}` 需要 values 或 min/max",
                code=E_PARAM_INVALID,
                details={"param": param},
            )
        default = raw.get("default")
        if default is not None:
            parsed = _parse_int(default) if kind == "int" else _parse_float(default)
            if parsed is None:
                raise UsageError(
                    f"参数 `{param}` 的 default 类型非法",
                    code=E_PARAM_VALUE,
                    details={"param": param},
                )
            if values is not None:
                canonical = str(parsed) if kind == "int" else _format_float(parsed)
                if canonical not in values:
                    raise UsageError(
                        f"参数 `{param}` 的 default 不在 values 中",
                        code=E_PARAM_VALUE,
                        details={"param": param, "default": canonical},
                    )
                default = canonical
            else:
                if minimum is not None and maximum is not None:
                    if not (minimum <= parsed <= maximum):
                        raise UsageError(
                            f"参数 `{param}` 的 default 超出范围",
                            code=E_PARAM_RANGE,
                            details={
                                "param": param,
                                "default": parsed,
                                "min": minimum,
                                "max": maximum,
                            },
                        )
                default = _format_float(float(parsed))

    when_raw = raw.get("when")
    when = _normalize_condition(when_raw) if when_raw is not None else None
    result: dict[str, Any] = {
        "type": kind,
        "values": values,
        "min": minimum,
        "max": maximum,
        "step": step,
        "continuous": bool(continuous),
        "default": default,
        "description": (
            str(raw["description"]) if raw.get("description") is not None else None
        ),
        "unsafe": bool(raw.get("unsafe", False)),
        "locked": bool(raw.get("locked", False)),
        "when": when,
    }
    # Optional fields are only emitted when set so fingerprints of pre-existing
    # schemas stay stable and normalisation remains idempotent.
    if points_value is not None:
        result["points"] = points_value
    if log_scale_value is not None:
        result["log_scale"] = log_scale_value
    return result


def legacy_to_schema(space: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a legacy ``{param: [values...]}`` mapping to a schema."""
    if not isinstance(space, Mapping):
        raise UsageError(
            "参数空间必须是对象",
            code=E_SPACE_INVALID,
            details={"value_type": type(space).__name__},
        )
    params_input: dict[str, Any] = {}
    for raw_name, raw_values in space.items():
        name = str(raw_name)
        if name in params_input:
            raise UsageError(
                f"参数名重复: {name}",
                code=E_PARAM_INVALID,
                details={"param": name},
            )
        params_input[name] = {
            "type": "categorical",
            "values": _legacy_values(raw_values, name),
        }
    return normalize_space({"params": params_input})


def normalize_space(spec: Any) -> dict[str, Any]:
    """Normalise legacy mappings or schema objects into the versioned schema.

    The returned dict has the fixed shape::

        {
          "schema_version": 1,
          "kind": "vision_search_space",
          "params": {name: {type, values, min, max, step, continuous,
                            default, description, unsafe, locked, when}},
          "conditions": [{when, name, description}, ...],
        }

    Parameter names are sorted for deterministic grids and fingerprints.
    """
    if not isinstance(spec, Mapping):
        raise UsageError(
            "参数空间必须是对象",
            code=E_SPACE_INVALID,
            details={"value_type": type(spec).__name__},
        )
    payload = {str(key): value for key, value in spec.items()}

    version = payload.get("schema_version")
    if version is not None and version != SCHEMA_VERSION:
        raise UsageError(
            f"不支持的 schema_version: {version} (支持 {SCHEMA_VERSION})",
            code=E_SPACE_VERSION,
            details={"schema_version": version, "supported": SCHEMA_VERSION},
        )
    kind = payload.get("kind")
    if kind is not None and kind != SCHEMA_KIND:
        raise UsageError(
            f"未知参数空间 kind: {kind}",
            code=E_SPACE_INVALID,
            details={"kind": kind},
        )

    if "params" in payload:
        raw_params = payload.get("params")
        if not isinstance(raw_params, Mapping):
            raise UsageError("params 必须是对象", code=E_SPACE_INVALID)
        conditions = _normalize_top_conditions(payload.get("conditions"))
    else:
        raw_params = {
            key: value
            for key, value in payload.items()
            if key not in ("schema_version", "kind", "conditions")
        }
        conditions = _normalize_top_conditions(payload.get("conditions"))

    if not raw_params:
        raise UsageError("参数空间不能为空", code=E_SPACE_EMPTY)

    normalized_input: dict[str, Any] = {}
    for raw_name, value in raw_params.items():
        name = str(raw_name)
        if name in normalized_input:
            raise UsageError(
                f"参数名重复: {name}",
                code=E_PARAM_INVALID,
                details={"param": name},
            )
        normalized_input[name] = value

    params: dict[str, Any] = {}
    for raw_name in sorted(normalized_input):
        params[raw_name] = _normalize_param_spec(
            raw_name, normalized_input[raw_name]
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SCHEMA_KIND,
        "params": params,
        "conditions": conditions,
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _topological_order(schema: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    params = schema["params"]
    dependencies: dict[str, set[str]] = {}
    for name, spec in params.items():
        refs = set(_condition_refs(spec.get("when")))
        dependencies[name] = {ref for ref in refs if ref in params}
    indegree = {name: 0 for name in params}
    children: dict[str, list[str]] = {name: [] for name in params}
    for name, refs in dependencies.items():
        for ref in refs:
            indegree[name] += 1
            children[ref].append(name)
    heap = [name for name, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        name = heapq.heappop(heap)
        order.append(name)
        for child in sorted(children[name]):
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(heap, child)
    if len(order) != len(params):
        cycle = sorted(name for name, degree in indegree.items() if degree > 0)
        return order, cycle
    return order, []


def _check_schema(schema: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    params = schema.get("params") or {}
    if not params:
        errors.append({"code": E_SPACE_EMPTY, "message": "参数空间不能为空"})
        return errors, warnings

    for name, spec in params.items():
        if spec.get("type") not in PARAM_TYPES:
            errors.append(
                {
                    "code": E_PARAM_INVALID,
                    "message": f"参数 `{name}` 的 type 非法",
                    "param": name,
                    "type": spec.get("type"),
                }
            )
            continue
        values = spec.get("values")
        if spec.get("continuous"):
            if spec.get("min") is None or spec.get("max") is None:
                errors.append(
                    {
                        "code": E_PARAM_RANGE,
                        "message": f"连续参数 `{name}` 缺少 min/max",
                        "param": name,
                    }
                )
            warnings.append(
                {
                    "code": E_GRID_UNBOUNDED,
                    "message": (
                        f"连续参数 `{name}` 默认按 continuous_points(10) "
                        "生成均匀网格点"
                    ),
                    "param": name,
                }
            )
        elif values is None:
            # A numeric range too large to enumerate is sampleable but not a grid.
            if spec.get("min") is None or spec.get("max") is None:
                errors.append(
                    {
                        "code": E_PARAM_RANGE,
                        "message": f"参数 `{name}` 缺少候选值或范围",
                        "param": name,
                    }
                )
            else:
                warnings.append(
                    {
                        "code": E_GRID_UNBOUNDED,
                        "message": f"参数 `{name}` 的值过多，网格展开不可用",
                        "param": name,
                    }
                )
        elif not values:
            errors.append(
                {
                    "code": E_PARAM_INVALID,
                    "message": f"参数 `{name}` 没有候选值",
                    "param": name,
                }
            )

    # Unknown references in per-param guards and global conditions.
    known = set(params)
    for name, spec in params.items():
        for ref in _condition_refs(spec.get("when")):
            if ref not in known:
                errors.append(
                    {
                        "code": E_CONDITION_UNKNOWN_PARAM,
                        "message": f"参数 `{name}` 的 when 引用了未知参数 `{ref}`",
                        "param": name,
                        "reference": ref,
                    }
                )
    for index, condition in enumerate(schema.get("conditions") or []):
        for ref in _condition_refs(condition.get("when")):
            if ref not in known:
                errors.append(
                    {
                        "code": E_CONDITION_UNKNOWN_PARAM,
                        "message": f"conditions[{index}] 引用了未知参数 `{ref}`",
                        "index": index,
                        "reference": ref,
                    }
                )

    _order, cycle = _topological_order(schema)
    if cycle:
        errors.append(
            {
                "code": E_CONDITION_CYCLE,
                "message": f"条件依赖存在环: {', '.join(cycle)}",
                "params": cycle,
            }
        )
    return errors, warnings


def validate_space(schema: Any, *, raise_on_error: bool = True) -> dict[str, Any]:
    """Validate a legacy mapping or schema and return a structured report."""
    normalized = normalize_space(schema)
    errors, warnings = _check_schema(normalized)
    report = {
        "ok": not errors,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
        "schema": normalized,
        "fingerprint": space_fingerprint(normalized),
        "param_count": len(normalized["params"]),
        "condition_count": len(normalized["conditions"]),
    }
    if errors and raise_on_error:
        first = errors[0]
        raise ValidationError(
            f"参数空间校验失败: {first['message']}",
            code=str(first.get("code") or "VALIDATION_ERROR"),
            details=report,
        )
    return report


def _prepare(schema: Any) -> dict[str, Any]:
    normalized = normalize_space(schema)
    errors, _warnings = _check_schema(normalized)
    if errors:
        first = errors[0]
        raise ValidationError(
            f"参数空间校验失败: {first['message']}",
            code=str(first.get("code") or "VALIDATION_ERROR"),
            details={"errors": errors, "schema": normalized},
        )
    return normalized


# ---------------------------------------------------------------------------
# Grid expansion
# ---------------------------------------------------------------------------


def _validate_continuous_points(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise UsageError(
            "continuous_points 必须是正整数",
            code=E_SPACE_INVALID,
            details={"continuous_points": value},
        )
    if value > MAX_GENERATED_VALUES:
        raise UsageError(
            f"continuous_points 不能超过 {MAX_GENERATED_VALUES}",
            code=E_PARAM_RANGE,
            details={"continuous_points": value},
        )
    return value


def _continuous_grid_values(
    spec: Mapping[str, Any], continuous_points: int
) -> list[str] | None:
    """Evenly spaced inclusive grid for a continuous numeric spec."""
    minimum = spec.get("min")
    maximum = spec.get("max")
    if minimum is None or maximum is None:
        return None
    kind = "int" if spec.get("type") == "int" else "float"
    return _generate_points_values(kind, minimum, maximum, continuous_points)


def _iter_prepared(
    schema: Mapping[str, Any],
    *,
    continuous_points: int | None = DEFAULT_CONTINUOUS_POINTS,
) -> Iterator[dict[str, str]]:
    order, _cycle = _topological_order(schema)
    params = schema["params"]
    conditions = schema.get("conditions") or []
    assignment: dict[str, str] = {}

    # Resolve grid values once.  Continuous specs are approximated with evenly
    # spaced inclusive points so grid expansion works without an explicit
    # ``points`` field; ``continuous_points=None`` requests the old strict
    # "unbounded" behaviour.
    effective_values: dict[str, list[str] | None] = {}
    for name, spec in params.items():
        values = spec.get("values")
        if values is None and spec.get("continuous") and continuous_points is not None:
            values = _continuous_grid_values(spec, continuous_points)
        effective_values[name] = values

    def emit() -> Iterator[dict[str, str]]:
        if not all(
            condition_holds(item.get("when"), assignment) for item in conditions
        ):
            return
        yield {name: assignment[name] for name in sorted(assignment)}

    def walk(index: int) -> Iterator[dict[str, str]]:
        if index == len(order):
            yield from emit()
            return
        name = order[index]
        spec = params[name]
        when = spec.get("when")
        if when is not None and not condition_holds(when, assignment):
            yield from walk(index + 1)
            return
        values = effective_values.get(name)
        if values is None:
            if spec.get("continuous"):
                raise UsageError(
                    f"参数 `{name}` 是连续参数（传 continuous_points 可生成网格）",
                    code=E_GRID_UNBOUNDED,
                    details={"param": name},
                )
            raise UsageError(
                f"参数 `{name}` 无法展开为网格（连续或值过多）",
                code=E_GRID_UNBOUNDED,
                details={"param": name},
            )
        for value in values:
            assignment[name] = value
            yield from walk(index + 1)
            assignment.pop(name, None)

    yield from walk(0)


def iter_values(
    schema: Any,
    *,
    continuous_points: int | None = DEFAULT_CONTINUOUS_POINTS,
) -> Iterator[dict[str, str]]:
    """Lazily yield all condition-valid grid assignments (no size guard).

    Continuous numeric specs without explicit ``values`` are expanded to
    ``continuous_points`` evenly spaced inclusive values (default 10); pass
    ``continuous_points=None`` to restore the strict ``GRID_UNBOUNDED`` error.
    """
    points = _validate_continuous_points(continuous_points)
    return _iter_prepared(_prepare(schema), continuous_points=points)


def expand_values(
    schema: Any,
    *,
    max_values: int = DEFAULT_MAX_GRID,
    continuous_points: int | None = DEFAULT_CONTINUOUS_POINTS,
) -> list[dict[str, str]]:
    """Expand the grid, raising ``SPACE_TOO_LARGE`` beyond ``max_values``.

    Continuous numeric specs are approximated with ``continuous_points``
    evenly spaced inclusive values (default 10); ``None`` raises
    ``GRID_UNBOUNDED`` like the historical behaviour.
    """
    if isinstance(max_values, bool) or not isinstance(max_values, int) or max_values < 0:
        raise UsageError(
            "max_values 必须是非负整数",
            code=E_SPACE_INVALID,
            details={"max_values": max_values},
        )
    points = _validate_continuous_points(continuous_points)
    prepared = _prepare(schema)
    out: list[dict[str, str]] = []
    for candidate in _iter_prepared(prepared, continuous_points=points):
        if len(out) >= max_values:
            raise UsageError(
                f"参数空间网格超过上限 {max_values}",
                code=E_SPACE_TOO_LARGE,
                details={"max_values": max_values, "param_count": len(prepared["params"])},
            )
        out.append(candidate)
    return out


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


def sample_value(spec: Mapping[str, Any], rng: random.Random) -> str:
    """Sample one canonical string value from a normalised parameter spec."""
    values = spec.get("values")
    if values is not None:
        return str(rng.choice(list(values)))
    minimum = spec.get("min")
    maximum = spec.get("max")
    if minimum is None or maximum is None:
        raise UsageError(
            "参数缺少可采样的值或范围",
            code=E_PARAM_INVALID,
            details={"param": spec.get("name")},
        )
    if spec.get("type") == "int":
        low = int(minimum)
        high = int(maximum)
        step = int(spec.get("step") or 1)
        steps = max(0, (high - low) // step)
        return str(low + rng.randint(0, steps) * step)
    low_f = float(minimum)
    high_f = float(maximum)
    step = spec.get("step")
    if step:
        steps = max(0, int(math.floor((high_f - low_f) / float(step) + 1e-9)))
        return _format_float(low_f + rng.randint(0, steps) * float(step))
    return _format_float(rng.uniform(low_f, high_f))


def sample_params(
    schema: Any,
    rng: random.Random | None = None,
    *,
    active_only: bool = True,
) -> dict[str, str]:
    """Sample one assignment respecting ``when`` activation by default."""
    prepared = _prepare(schema)
    if rng is None:
        rng = random.Random(0)
    order, _cycle = _topological_order(prepared)
    params = prepared["params"]
    assignment: dict[str, str] = {}
    for name in order:
        spec = params[name]
        when = spec.get("when")
        if active_only and when is not None and not condition_holds(when, assignment):
            continue
        assignment[name] = sample_value(spec, rng)
    return {name: assignment[name] for name in sorted(assignment)}


def _params_key(params: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((str(key), value_to_string(value)) for key, value in params.items())
    )


def _conditions_ok_prepared(
    schema: Mapping[str, Any], params: Mapping[str, Any]
) -> bool:
    return all(
        condition_holds(item.get("when"), params)
        for item in (schema.get("conditions") or [])
    )


def conditions_ok(schema: Any, params: Mapping[str, Any]) -> bool:
    """Return True when all global conditions hold for the assignment."""
    return _conditions_ok_prepared(_prepare(schema), params)


def sample_candidates(
    schema: Any,
    n: int,
    seed: int = 0,
) -> list[dict[str, str]]:
    """Return up to ``n`` unique, deterministic, condition-valid candidates."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise UsageError("n 必须是整数", code=E_SPACE_INVALID)
    if n <= 0:
        return []
    prepared = _prepare(schema)
    rng = random.Random(int(seed))
    seen: set[tuple[tuple[str, str], ...]] = set()
    out: list[dict[str, str]] = []
    attempts = 0
    max_attempts = max(200, n * 200)
    while len(out) < n and attempts < max_attempts:
        attempts += 1
        candidate = sample_params(prepared, rng)
        if not _conditions_ok_prepared(prepared, candidate):
            continue
        key = _params_key(candidate)
        if key in seen:
            continue
        seen.add(key)
        out.append(candidate)
    return out


# ---------------------------------------------------------------------------
# Assignment checks
# ---------------------------------------------------------------------------


def param_names(schema: Any) -> list[str]:
    """Parameter names in deterministic dependency (topological) order."""
    return _topological_order(_prepare(schema))[0]


def param_values(schema: Any, name: str) -> list[str]:
    """Return the discrete values of one parameter (raises if unbounded)."""
    prepared = _prepare(schema)
    spec = prepared["params"].get(str(name))
    if spec is None:
        raise UsageError(
            f"未知参数: {name}",
            code=E_PARAM_UNKNOWN,
            details={"param": str(name)},
        )
    values = spec.get("values")
    if values is None:
        raise UsageError(
            f"参数 `{name}` 无法枚举（连续或值过多）",
            code=E_GRID_UNBOUNDED,
            details={"param": str(name)},
        )
    return list(values)


def active_param_names(schema: Any, params: Mapping[str, Any]) -> list[str]:
    """Return the parameters that are active for a given assignment."""
    prepared = _prepare(schema)
    order, _cycle = _topological_order(prepared)
    provided = {str(key): value_to_string(value) for key, value in (params or {}).items()}
    active: list[str] = []
    for name in order:
        when = prepared["params"][name].get("when")
        if when is None or condition_holds(when, provided):
            active.append(name)
    return sorted(active)


def params_active(schema: Any, params: Mapping[str, Any]) -> bool:
    """True when ``params`` sets exactly the active parameter set."""
    prepared = _prepare(schema)
    provided = {str(key): value_to_string(value) for key, value in (params or {}).items()}
    if set(provided) - set(prepared["params"]):
        return False
    return set(provided) == set(active_param_names(prepared, provided))


def _coerce_value(spec: Mapping[str, Any], raw: Any) -> str:
    kind = spec.get("type")
    if kind == "bool":
        parsed = _parse_bool(raw)
        if parsed is None:
            raise ValidationError(
                f"布尔参数值非法: {raw!r}",
                code=E_PARAM_TYPE,
                details={"value": repr(raw)},
            )
        value = "true" if parsed else "false"
        if value not in (spec.get("values") or []):
            raise ValidationError(
                f"布尔参数值不在允许范围: {value}",
                code=E_PARAM_VALUE,
                details={"value": value, "allowed": spec.get("values")},
            )
        return value
    if kind == "categorical":
        value = value_to_string(raw)
        if value not in (spec.get("values") or []):
            raise ValidationError(
                f"参数值不在候选列表: {value}",
                code=E_PARAM_VALUE,
                details={"value": value, "allowed": spec.get("values")},
            )
        return value
    if kind == "int":
        parsed = _parse_int(raw)
        if parsed is None:
            raise ValidationError(
                f"int 参数值非法: {raw!r}",
                code=E_PARAM_TYPE,
                details={"value": repr(raw)},
            )
    else:
        parsed = _parse_float(raw)
        if parsed is None:
            raise ValidationError(
                f"float 参数值非法: {raw!r}",
                code=E_PARAM_TYPE,
                details={"value": repr(raw)},
            )
    values = spec.get("values")
    minimum = spec.get("min")
    maximum = spec.get("max")
    if minimum is not None and maximum is not None:
        if not (float(minimum) <= float(parsed) <= float(maximum)):
            raise ValidationError(
                f"参数值超出范围 [{minimum}, {maximum}]: {parsed}",
                code=E_PARAM_RANGE,
                details={"value": parsed, "min": minimum, "max": maximum},
            )
    if values is not None:
        canonical = str(parsed) if kind == "int" else _format_float(parsed)
        if canonical not in values:
            raise ValidationError(
                f"参数值不在候选列表: {canonical}",
                code=E_PARAM_VALUE,
                details={"value": canonical, "allowed": values},
            )
        return canonical
    if minimum is None or maximum is None:
        raise ValidationError(
            "数值参数缺少范围",
            code=E_PARAM_RANGE,
        )
    if not (float(minimum) <= float(parsed) <= float(maximum)):
        raise ValidationError(
            f"参数值超出范围 [{minimum}, {maximum}]: {parsed}",
            code=E_PARAM_RANGE,
            details={"value": parsed, "min": minimum, "max": maximum},
        )
    return str(parsed) if kind == "int" else _format_float(float(parsed))


def validate_params(
    schema: Any,
    params: Mapping[str, Any],
    *,
    require_all: bool = True,
    reject_inactive: bool = True,
    apply_defaults: bool = False,
    raise_on_error: bool = True,
) -> dict[str, Any]:
    """Validate a parameter assignment against the schema.

    Checks unknown keys, types, ranges, membership, conditional activation and
    global conditions.  ``require_all`` demands every active parameter be
    present; with ``apply_defaults`` a missing active parameter is filled from
    its ``default`` before that check.  Failed rows are reported in ``errors``
    and, by default, raise :class:`ValidationError` with structured details.
    """
    prepared = _prepare(schema)
    if not isinstance(params, Mapping):
        raise UsageError(
            "params 必须是对象",
            code=E_SPACE_INVALID,
            details={"value_type": type(params).__name__},
        )
    raw = {str(key): value for key, value in params.items()}
    errors: list[dict[str, Any]] = []
    unknown = sorted(set(raw) - set(prepared["params"]))
    for name in unknown:
        errors.append(
            {
                "code": E_PARAM_UNKNOWN,
                "message": f"未知参数: {name}",
                "param": name,
            }
        )
    assignment_input = {name: value_to_string(value) for name, value in raw.items()}
    order, _cycle = _topological_order(prepared)
    normalized: dict[str, str] = {}
    active: list[str] = []
    applied_defaults: list[str] = []
    for name in order:
        spec = prepared["params"][name]
        when = spec.get("when")
        is_active = when is None or condition_holds(when, assignment_input)
        if is_active:
            active.append(name)
        if not is_active:
            if name in raw and reject_inactive:
                errors.append(
                    {
                        "code": E_PARAM_INACTIVE,
                        "message": f"参数 `{name}` 在当前条件下未激活",
                        "param": name,
                    }
                )
            continue
        if name not in raw:
            if apply_defaults and spec.get("default") is not None:
                normalized[name] = str(spec["default"])
                applied_defaults.append(name)
                continue
            if require_all:
                errors.append(
                    {
                        "code": E_PARAM_MISSING,
                        "message": f"缺少激活参数: {name}",
                        "param": name,
                    }
                )
            continue
        try:
            normalized[name] = _coerce_value(spec, raw[name])
        except ValidationError as exc:
            errors.append(
                {
                    "code": exc.code,
                    "message": str(exc),
                    "param": name,
                    **(exc.details or {}),
                }
            )
    if require_all and not unknown:
        if not _conditions_ok_prepared(prepared, normalized):
            errors.append(
                {
                    "code": E_CONDITION_UNMET,
                    "message": "参数组合不满足全局条件",
                    "conditions": [
                        item.get("name") or "condition"
                        for item in (prepared.get("conditions") or [])
                    ],
                }
            )
    report = {
        "ok": not errors,
        "errors": errors,
        "error_count": len(errors),
        "params": normalized,
        "active": active,
        "provided": sorted(raw),
        "applied_defaults": applied_defaults,
        "fingerprint": space_fingerprint(prepared),
    }
    if errors and raise_on_error:
        first = errors[0]
        raise ValidationError(
            f"参数校验失败: {first['message']}",
            code=str(first.get("code") or "VALIDATION_ERROR"),
            details=report,
        )
    return report


# ---------------------------------------------------------------------------
# Fingerprint / legacy conversion
# ---------------------------------------------------------------------------


def space_fingerprint(schema: Any) -> str:
    """Deterministic SHA-256 of the semantic space definition (no timestamps)."""
    prepared = normalize_space(schema)
    payload = json.dumps(
        prepared, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def schema_to_legacy(schema: Any) -> dict[str, list[str]]:
    """Best-effort conversion back to ``{param: [values...]}``.

    Conditional guards are ignored (legacy spaces cannot express them) and
    continuous/unbounded parameters raise ``GRID_UNBOUNDED``.
    """
    prepared = _prepare(schema)
    out: dict[str, list[str]] = {}
    for name in sorted(prepared["params"]):
        values = prepared["params"][name].get("values")
        if values is None:
            raise UsageError(
                f"参数 `{name}` 无法转换为 legacy（连续或值过多）",
                code=E_GRID_UNBOUNDED,
                details={"param": name},
            )
        out[name] = list(values)
    return out


__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA_KIND",
    "DEFAULT_MAX_GRID",
    "DEFAULT_CONTINUOUS_POINTS",
    "PARAM_TYPES",
    "CONDITION_OPS",
    "active_param_names",
    "condition_holds",
    "conditions_ok",
    "expand_values",
    "iter_values",
    "legacy_to_schema",
    "normalize_space",
    "param_names",
    "param_values",
    "params_active",
    "sample_candidates",
    "sample_params",
    "sample_value",
    "schema_to_legacy",
    "space_fingerprint",
    "validate_params",
    "validate_space",
    "value_to_string",
]
