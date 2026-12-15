"""Declarative post-command automation rules (``after X succeeds, run Y``).

This is *configuration*, not a shell hook.  Rules are JSON, execute in-process
through the normal argparse parser/handler pair, never spawn a subprocess, and
carry hard-coded safety checks:

* a target denylist (``daemon.*`` / ``remote.*`` / ``ui.*`` / ``automation.*``);
* a mutating-target guard (``allow_mutating:true`` is required);
* no implicit ``--apply`` (``apply:"inherit"`` only forwards a parent ``--apply``);
* a one-level recursion guard so automated children never trigger more rules;
* malformed/missing files simply disable automation.

These rules are for user/field extensions.  Built-in gates (``assert_no_holders``,
baseline checks, readback verification, scripts pre-compilation) remain hard-coded
in their owning domains and are never replaced by a rule.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from . import command_registry
from .config import RuntimeConfig
from .envelope import CommandResult
from .errors import CliError

RULES_VERSION = 1
DEFAULT_APPLY = "never"
VALID_APPLY = ("never", "inherit")
VALID_ON_ERROR = ("report", "ignore")
DENIED_TARGET_DOMAINS = frozenset({"daemon", "remote", "ui", "automation"})
IGNORED_PARENT_PREFIXES = ("automation.", "daemon.")
NO_AUTO_ENV = "VCLI_NO_AUTO"

_SHELL_CHARS = frozenset("|&;<>`\n\r")
_TEMPLATE_RE = re.compile(r"\$\{([^{}]+)\}")
_MISSING = object()
_GUARD = threading.local()
_COMMAND_INDEX = {
    tuple(spec.command): spec for spec in command_registry.COMMAND_REGISTRY.values()
}


@dataclass(frozen=True)
class AutomationRule:
    """One validated rule.  Invalid rules are dropped at load time."""

    id: str
    on_op: str
    when: Mapping[str, Any] | None
    command: tuple[str, ...]
    args: tuple[str, ...]
    apply: str
    on_error: str
    allow_mutating: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "on": {"op": self.on_op},
            "when": dict(self.when) if self.when is not None else None,
            "run": {"command": " ".join(self.command), "args": list(self.args)},
            "apply": self.apply,
            "on_error": self.on_error,
            "allow_mutating": self.allow_mutating,
        }


@dataclass(frozen=True)
class LoadedRules:
    path: Path
    exists: bool
    enabled: bool
    version: int | None
    rules: tuple[AutomationRule, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


class MissingTemplatePath(Exception):
    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


# ---------------------------------------------------------------------------
# Rules file discovery and validation
# ---------------------------------------------------------------------------


def resolve_rules_path(cfg: RuntimeConfig, override: str | Path | None = None) -> Path:
    raw = str(override).strip() if override is not None else ""
    if raw:
        return Path(raw).expanduser().resolve()
    return (cfg.state_dir / "automation" / "rules.json").resolve()


def load_rules(
    cfg: RuntimeConfig, rules_path: str | Path | None = None
) -> LoadedRules:
    """Read and validate the rules file; never raises for user/config errors."""
    path = resolve_rules_path(cfg, rules_path)
    if not path.is_file():
        return LoadedRules(
            path=path,
            exists=False,
            enabled=False,
            version=None,
            rules=(),
            errors=(),
            warnings=(f"规则文件不存在: {path}",),
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return LoadedRules(
            path=path,
            exists=True,
            enabled=False,
            version=None,
            rules=(),
            errors=(f"无法读取规则文件: {exc}",),
            warnings=(),
        )
    try:
        document = json.loads(raw_text)
    except ValueError as exc:
        return LoadedRules(
            path=path,
            exists=True,
            enabled=False,
            version=None,
            rules=(),
            errors=(f"规则文件不是合法 JSON: {exc}",),
            warnings=(),
        )
    return _validate_document(path, document)


def _validate_document(path: Path, document: Any) -> LoadedRules:
    errors: list[str] = []
    if not isinstance(document, dict):
        return LoadedRules(
            path=path,
            exists=True,
            enabled=False,
            version=None,
            rules=(),
            errors=("规则文件顶层必须为 JSON 对象",),
            warnings=(),
        )

    version = document.get("version")
    if isinstance(version, bool) or version != RULES_VERSION:
        errors.append(f"version 必须为 {RULES_VERSION}")
    enabled_raw = document.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        errors.append("enabled 必须为布尔值")
        enabled = True
    else:
        enabled = enabled_raw

    raw_rules = document.get("rules", [])
    if not isinstance(raw_rules, list):
        errors.append("rules 必须为数组")
        raw_rules = []

    rules: list[AutomationRule] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_rules):
        rule = _parse_rule(raw, index, errors)
        if rule is None:
            continue
        if rule.id in seen_ids:
            errors.append(f"rules[{index}]: 重复的规则 id: {rule.id}")
            continue
        seen_ids.add(rule.id)
        rules.append(rule)

    return LoadedRules(
        path=path,
        exists=True,
        enabled=enabled,
        version=version if isinstance(version, int) else None,
        rules=tuple(rules),
        errors=tuple(errors),
        warnings=(),
    )


def _parse_rule(raw: Any, index: int, errors: list[str]) -> AutomationRule | None:
    prefix = f"rules[{index}]"
    local: list[str] = []
    if not isinstance(raw, dict):
        errors.append(f"{prefix}: 规则必须为 JSON 对象")
        return None

    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id.strip():
        local.append("id 必须为非空字符串")

    on = raw.get("on")
    op: str | None = None
    if not isinstance(on, dict):
        local.append("on 必须为对象")
    else:
        op_raw = on.get("op")
        if not isinstance(op_raw, str) or not op_raw.strip():
            local.append("on.op 必须为非空字符串")
        elif op_raw != "*" and op_raw not in command_registry.COMMAND_REGISTRY:
            local.append(f"on.op 未知操作: {op_raw}")
        else:
            op = op_raw

    when = raw.get("when", None)
    if when is not None:
        if not isinstance(when, dict) or not when:
            local.append("when 必须为非空对象（省略时默认 returncode==0）")
        else:
            for key, value in when.items():
                if not isinstance(key, str) or not key.strip():
                    local.append("when 的键必须为非空点路径")
                elif isinstance(value, dict) or not _is_json_scalar_or_list(value):
                    local.append(f"when.{key} 只支持 JSON 标量或数组")

    run = raw.get("run")
    command_tokens: tuple[str, ...] = ()
    run_args: tuple[str, ...] = ()
    if not isinstance(run, dict):
        local.append("run 必须为对象")
    else:
        command = run.get("command")
        if not isinstance(command, str) or not command.strip():
            local.append("run.command 必须为非空字符串")
        elif any(ch in _SHELL_CHARS for ch in command):
            local.append("run.command 不得包含 shell 元字符（| & ; < > `）")
        else:
            command_tokens = tuple(command.split())
            if not command_tokens:
                local.append("run.command 必须为非空字符串")
        raw_args = run.get("args", [])
        if not isinstance(raw_args, list):
            local.append("run.args 必须为字符串数组")
        elif any(not isinstance(item, str) for item in raw_args):
            local.append("run.args 必须为字符串数组")
        elif any("\n" in item or "\r" in item for item in raw_args):
            local.append("run.args 不得包含换行")
        elif any(item == "--apply" or item.startswith("--apply=") for item in raw_args):
            local.append(
                'run.args 不得包含 --apply；请用 apply:"inherit" 显式继承父命令'
            )
        else:
            run_args = tuple(raw_args)

    apply_mode = raw.get("apply", DEFAULT_APPLY)
    if apply_mode == "always":
        local.append('apply 不得为 "always"（禁止自动注入 --apply）')
    elif apply_mode not in VALID_APPLY:
        local.append('apply 必须为 "never" 或 "inherit"')

    on_error = raw.get("on_error", "report")
    if on_error not in VALID_ON_ERROR:
        local.append('on_error 必须为 "report" 或 "ignore"')

    allow_mutating = raw.get("allow_mutating", False)
    if not isinstance(allow_mutating, bool):
        local.append("allow_mutating 必须为布尔值")

    target = _COMMAND_INDEX.get(command_tokens) if command_tokens else None
    if command_tokens and target is None:
        local.append(f"run.command 未对应已注册命令: {' '.join(command_tokens)}")
    if target is not None:
        if target.domain in DENIED_TARGET_DOMAINS:
            local.append(f"禁止自动执行目标域: {target.domain}.*")
        if target.mutating and allow_mutating is not True:
            local.append(
                f"目标 {target.operation} 为 mutating，必须显式 allow_mutating:true"
            )

    if local:
        errors.extend(f"{prefix}: {message}" for message in local)
        return None
    if op is None or target is None:  # defensive; local already reported these
        return None
    return AutomationRule(
        id=rule_id.strip(),
        on_op=op,
        when=dict(when) if isinstance(when, dict) else None,
        command=command_tokens,
        args=run_args,
        apply=str(apply_mode),
        on_error=str(on_error),
        allow_mutating=bool(allow_mutating),
    )


def _is_json_scalar_or_list(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, list):
        return all(_is_json_scalar_or_list(item) for item in value)
    return False


# ---------------------------------------------------------------------------
# Read-only CLI reporting
# ---------------------------------------------------------------------------


def automation_list(
    cfg: RuntimeConfig, *, rules_path: str | Path | None = None
) -> CommandResult:
    loaded = load_rules(cfg, rules_path)
    data = {
        "source": str(loaded.path),
        "exists": loaded.exists,
        "enabled": loaded.enabled,
        "version": loaded.version,
        "count": len(loaded.rules),
        "rules": [rule.to_dict() for rule in loaded.rules],
        "errors": list(loaded.errors),
        "warnings": list(loaded.warnings),
    }
    if not loaded.exists:
        text = f"未找到自动跟随规则文件: {loaded.path}"
    elif not loaded.enabled:
        text = f"自动跟随规则已禁用 (enabled=false): {loaded.path}"
    else:
        lines = [
            f"自动跟随规则: {len(loaded.rules)} 条 (source={loaded.path}, enabled={loaded.enabled})"
        ]
        for rule in loaded.rules:
            lines.append(
                f"- {rule.id}: on {rule.on_op} -> {' '.join(rule.command)} "
                f"apply={rule.apply} allow_mutating={rule.allow_mutating}"
            )
        if loaded.errors:
            lines.append(f"校验错误: {len(loaded.errors)} 条（运行 automation validate 查看）")
        text = "\n".join(lines)
    return CommandResult(data=data, text=text)


def automation_validate(
    cfg: RuntimeConfig, *, rules_path: str | Path | None = None
) -> CommandResult:
    loaded = load_rules(cfg, rules_path)
    errors = list(loaded.errors)
    data = {
        "source": str(loaded.path),
        "exists": loaded.exists,
        "enabled": loaded.enabled,
        "version": loaded.version,
        "valid": not errors,
        "rule_count": len(loaded.rules),
        "rules": [rule.id for rule in loaded.rules],
        "errors": errors,
        "warnings": list(loaded.warnings),
    }
    if errors:
        text = "自动跟随规则校验失败:\n" + "\n".join(f"- {item}" for item in errors)
        return CommandResult(
            data=data,
            text=text,
            returncode=4,
            phase="validation",
            error="; ".join(errors),
        )
    if not loaded.exists:
        text = f"自动跟随规则文件不存在，未启用自动跟随: {loaded.path}"
    elif not loaded.enabled:
        text = f"自动跟随规则校验通过，但 enabled=false 已整体禁用: {len(loaded.rules)} 条"
    else:
        text = f"自动跟随规则校验通过: {len(loaded.rules)} 条 -> {loaded.path}"
    return CommandResult(data=data, text=text)


# ---------------------------------------------------------------------------
# Runtime execution
# ---------------------------------------------------------------------------


def is_disabled(
    args: Any | None = None, argv: list[str] | None = None
) -> bool:
    if os.environ.get(NO_AUTO_ENV) == "1":
        return True
    if args is not None and bool(getattr(args, "no_auto", False)):
        return True
    return bool(argv and "--no-auto" in argv)


def apply_after(
    result: CommandResult,
    *,
    args: Any | None = None,
    op: str | None = None,
    cfg: RuntimeConfig | None = None,
    argv: list[str] | None = None,
    disabled: bool = False,
    invoke: Callable[[list[str]], CommandResult] | None = None,
) -> CommandResult:
    """Run matching rules and attach ``data.automation`` to a copy of ``result``.

    Any failure inside the engine is swallowed: a user rule must never change a
    parent command's exit code or turn success into failure.
    """
    try:
        return _apply_after(
            result,
            args=args,
            op=op,
            cfg=cfg,
            argv=argv,
            disabled=disabled,
            invoke=invoke,
        )
    except Exception:
        return result


def _apply_after(
    result: CommandResult,
    *,
    args: Any | None,
    op: str | None,
    cfg: RuntimeConfig | None,
    argv: list[str] | None,
    disabled: bool,
    invoke: Callable[[list[str]], CommandResult] | None,
) -> CommandResult:
    if disabled or is_disabled(args, argv) or cfg is None:
        return result
    operation = str(op or getattr(args, "op", "") or "")
    if not operation or operation.startswith(IGNORED_PARENT_PREFIXES):
        return result
    if _guard_depth() > 0:
        return result

    override = getattr(args, "automation_rules", None) if args is not None else None
    loaded = load_rules(cfg, override)
    if (
        not loaded.exists
        or not loaded.enabled
        or not loaded.rules
        or loaded.errors
    ):
        return result

    context = _parent_context(operation, result)
    receipts: list[dict[str, Any]] = []
    _set_guard_depth(1)
    try:
        for rule in loaded.rules:
            receipt = _run_rule(rule, context, cfg, argv, invoke)
            if receipt is not None:
                receipts.append(receipt)
    finally:
        _set_guard_depth(0)

    if not receipts:
        return result
    base = result.data if isinstance(result.data, Mapping) else {}
    data = dict(base)
    data["automation"] = {"rules": receipts}
    return replace(result, data=data)


def _parent_context(operation: str, result: CommandResult) -> dict[str, Any]:
    returncode = int(getattr(result, "returncode", 0) or 0)
    raw_data = result.data
    data = dict(raw_data) if isinstance(raw_data, Mapping) else raw_data
    return {
        "operation": operation,
        "returncode": returncode,
        "ok": returncode == 0,
        "phase": "ok" if returncode == 0 else (result.phase or "error"),
        "data": data,
        "error": result.error,
    }


def _run_rule(
    rule: AutomationRule,
    context: Mapping[str, Any],
    cfg: RuntimeConfig,
    parent_argv: list[str] | None,
    invoke: Callable[[list[str]], CommandResult] | None,
) -> dict[str, Any] | None:
    parent_op = str(context.get("operation") or "")
    if rule.on_op != "*" and rule.on_op != parent_op:
        return None
    if rule.when is None:
        if context.get("returncode") != 0:
            return None
    elif not _conditions_match(rule.when, context):
        return None

    started = time.monotonic()
    target = _COMMAND_INDEX.get(rule.command)
    if target is None:
        return _skipped(rule, " ".join(rule.command), "未知目标命令", started)
    if target.domain in DENIED_TARGET_DOMAINS:
        return _skipped(
            rule, target.operation, f"禁止自动执行目标域: {target.domain}.*", started
        )
    if target.mutating and not rule.allow_mutating:
        return _skipped(
            rule, target.operation, "目标为 mutating 但未 allow_mutating", started
        )
    if rule.apply not in VALID_APPLY:
        return _skipped(rule, target.operation, f"非法 apply: {rule.apply}", started)

    try:
        substituted = [_substitute(item, context) for item in rule.args]
    except MissingTemplatePath as exc:
        return _skipped(
            rule, target.operation, f"缺少模板路径: {exc.path}", started
        )

    child_argv = _config_argv(cfg) + list(rule.command) + substituted
    if (
        rule.apply == "inherit"
        and target.supports_apply
        and any(token == "--apply" for token in (parent_argv or []))
    ):
        child_argv.append("--apply")

    child = _invoke_safely(invoke or _default_invoke, child_argv)
    returncode = int(child.returncode)
    receipt: dict[str, Any] = {
        "id": rule.id,
        "op": target.operation,
        "ok": returncode == 0,
        "returncode": returncode,
        "phase": "ok" if returncode == 0 else child.phase,
        "skipped": False,
        "reason": child.error if returncode != 0 else None,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 2),
    }
    if child.data:
        receipt["data"] = (
            dict(child.data) if isinstance(child.data, Mapping) else child.data
        )
    if returncode != 0 and rule.on_error == "ignore":
        receipt["reported"] = False
    return receipt


def _skipped(
    rule: AutomationRule, op: str, reason: str, started: float
) -> dict[str, Any]:
    return {
        "id": rule.id,
        "op": op,
        "ok": False,
        "returncode": None,
        "phase": "skipped",
        "skipped": True,
        "reason": reason,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 2),
    }


def _conditions_match(
    when: Mapping[str, Any], context: Mapping[str, Any]
) -> bool:
    for path, expected in when.items():
        found = _resolve_path(context, str(path))
        if found is _MISSING or not _json_equal(found, expected):
            return False
    return True


def _resolve_path(cursor: Any, path: str) -> Any:
    current = cursor
    for part in path.split("."):
        if not part:
            return _MISSING
        if isinstance(current, Mapping):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, (list, tuple)):
            try:
                index = int(part)
            except ValueError:
                return _MISSING
            if index < 0:
                index += len(current)
            if index < 0 or index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _json_equal(left: Any, right: Any) -> bool:
    """Exact JSON-like equality; ``true`` never equals ``1``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return (
            isinstance(left, bool)
            and isinstance(right, bool)
            and left == right
        )
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return set(left) == set(right) and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def _substitute(template: str, context: Mapping[str, Any]) -> str:
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        value = _resolve_path(context, path)
        if value is _MISSING:
            missing.append(path)
            return ""
        return _stringify(value)

    rendered = _TEMPLATE_RE.sub(_replace, template)
    if missing:
        raise MissingTemplatePath(missing[0])
    return rendered


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _config_argv(cfg: RuntimeConfig) -> list[str]:
    return [
        "--bin-dir",
        str(cfg.bin_dir),
        "--project-dir",
        str(cfg.project_dir),
        "--state-dir",
        str(cfg.state_dir),
    ]


def _default_invoke(argv: list[str]) -> CommandResult:
    """Parse and call one child command in-process (never ``cli.main``)."""
    from .cli import build_parser

    parser = build_parser()
    child_args = parser.parse_args(argv)
    handler = getattr(child_args, "handler", None)
    if handler is None:
        raise RuntimeError("自动跟随目标命令没有可执行 handler")
    return handler(child_args)


def _invoke_safely(
    invoke: Callable[[list[str]], CommandResult], argv: list[str]
) -> CommandResult:
    try:
        result = invoke(argv)
        if isinstance(result, CommandResult):
            return result
        return CommandResult(data={"result": result})
    except CliError as exc:
        return CommandResult(
            data=exc.details,
            returncode=exc.returncode,
            phase=exc.phase,
            error=str(exc),
        )
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return CommandResult(
            data={},
            returncode=code,
            phase="parse",
            error="自动跟随子命令参数解析失败",
        )
    except Exception as exc:  # noqa: BLE001 - a rule must not break the parent
        return CommandResult(
            data={"exception_type": type(exc).__name__},
            returncode=5,
            phase="internal",
            error=f"{type(exc).__name__}: {exc}",
        )


def _guard_depth() -> int:
    return int(getattr(_GUARD, "depth", 0))


def _set_guard_depth(value: int) -> None:
    _GUARD.depth = value
