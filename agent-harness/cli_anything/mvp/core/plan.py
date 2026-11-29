"""Safe, preview-only operation plans for the cli-anything MVP adapter.

A plan is data, not a shell script. It is validated before any VisionCLI
command is considered, and phase 2 never passes ``--apply``. The existing
VisionCLI remains the only implementation of mutations.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

from . import backend

VERSION = 1


class PlanError(ValueError):
    """Raised for malformed or unsafe plans."""


_MUTATING_OPS = {"project.new", "component.add", "component.set", "tool.add", "route.set"}
_READONLY_OPS = {"project.validate", "project.resources"}
_ALLOWED_OPS = _MUTATING_OPS | _READONLY_OPS


def load(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PlanError("计划文件无法读取或不是 UTF-8 JSON: %s" % exc) from exc
    if not isinstance(data, dict):
        raise PlanError("计划根节点必须是 JSON 对象")
    return data


def _text(value: Any, field: str, errors: list[str]) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        errors.append("%s 必须是非空字符串" % field)
        return None
    if "\x00" in value or ".." in value.replace("\\", "/").split("/"):
        errors.append("%s 含有不安全路径片段" % field)
        return None
    return value.strip()


def _bool(value: Any, field: str, errors: list[str], default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        errors.append("%s 必须是布尔值" % field)
        return default
    return value


def _project_for(op: dict, index: int, plan_project: str, errors: list[str]) -> Optional[str]:
    value = op.get("project", plan_project)
    project = _text(value, "operations[%d].project" % index, errors)
    if project and project != plan_project:
        errors.append("operations[%d].project 必须与顶层 project 一致" % index)
    return project


def _source(op: dict, index: int, errors: list[str]) -> None:
    has_from = bool(op.get("from"))
    has_from_project = bool(op.get("from_project"))
    if has_from and has_from_project:
        errors.append("operations[%d] 的 from 与 from_project 不能同时存在" % index)
    if not has_from and not has_from_project:
        errors.append("operations[%d] 必须明确 from 或 from_project" % index)
    if has_from:
        _text(op.get("from"), "operations[%d].from" % index, errors)
    if has_from_project:
        _text(op.get("from_project"), "operations[%d].from_project" % index, errors)


def validate(data: dict) -> dict:
    """Return structured findings without touching the host or project files."""
    errors: list[str] = []
    warnings: list[str] = []
    if data.get("version") != VERSION:
        errors.append("version 必须为 %d" % VERSION)
    project = _text(data.get("project"), "project", errors)
    operations = data.get("operations")
    if not isinstance(operations, list) or not operations:
        errors.append("operations 必须是非空数组")
        operations = []

    normalized = []
    for index, op in enumerate(operations):
        if not isinstance(op, dict):
            errors.append("operations[%d] 必须是对象" % index)
            continue
        kind = _text(op.get("op"), "operations[%d].op" % index, errors)
        if not kind or kind not in _ALLOWED_OPS:
            if kind:
                errors.append("operations[%d] 不支持操作 %s" % (index, kind))
            continue
        target = _project_for(op, index, project or "", errors)
        if kind == "project.new":
            name = _text(op.get("name", project), "operations[%d].name" % index, errors)
            if name and project and name != project:
                errors.append("operations[%d].name 必须与顶层 project 一致" % index)
            blank = _bool(op.get("blank"), "operations[%d].blank" % index, errors)
            source = op.get("from")
            if blank and source:
                errors.append("operations[%d] 的 blank 与 from 不能同时使用" % index)
            if not blank and not source:
                errors.append("operations[%d] 必须指定 blank=true 或 from" % index)
            if source:
                _text(source, "operations[%d].from" % index, errors)
        elif kind == "component.add":
            _text(op.get("type"), "operations[%d].type" % index, errors)
            _bool(op.get("runtime_check"), "operations[%d].runtime_check" % index, errors)
            _bool(op.get("auto_tools"), "operations[%d].auto_tools" % index, errors)
            _source(op, index, errors)
        elif kind == "tool.add":
            _text(op.get("detector"), "operations[%d].detector" % index, errors)
            _text(op.get("type"), "operations[%d].type" % index, errors)
            _source(op, index, errors)
        elif kind == "component.set":
            _text(op.get("key"), "operations[%d].key" % index, errors)
            if "value" not in op:
                errors.append("operations[%d].value 缺失" % index)
        elif kind == "route.set":
            _text(op.get("slot"), "operations[%d].slot" % index, errors)
            clear = _bool(op.get("clear"), "operations[%d].clear" % index, errors)
            endpoints = op.get("endpoints")
            if not clear:
                _text(endpoints, "operations[%d].endpoints" % index, errors)
            if _bool(op.get("line"), "operations[%d].line" % index, errors) and not op.get("points"):
                warnings.append("operations[%d] line=true 但没有 points；预览不会猜测折点" % index)
        elif kind in _READONLY_OPS:
            pass
        normalized.append({"index": index, "op": kind, "project": target})

    return {
        "ok": not errors,
        "version": data.get("version"),
        "project": project,
        "operation_count": len(operations),
        "errors": errors,
        "warnings": warnings,
        "operations": normalized,
    }


def _flag(args: list[str], name: str, value: Any) -> None:
    if value is not None:
        args.extend([name, str(value)])


def compile_operation(op: dict, plan_project: str) -> tuple[list[str], bool]:
    """Compile a validated operation to an mvpcli argv list, never --apply."""
    kind = op["op"]
    project = op.get("project", plan_project)
    if kind == "project.new":
        args = ["project", "new", op.get("name", project)]
        if op.get("blank"):
            args.append("--blank")
        else:
            _flag(args, "--from", op.get("from"))
        if op.get("no_webapi"):
            args.append("--no-webapi")
        return args, True
    if kind == "component.add":
        args = ["mvp", "comp", "add", project, op["type"]]
        _flag(args, "--from", op.get("from"))
        _flag(args, "--from-project", op.get("from_project"))
        _flag(args, "--as", op.get("as"))
        if op.get("canvas") is True:
            args.append("--canvas")
        elif op.get("canvas") is False:
            args.append("--no-canvas")
        if op.get("runtime_check"):
            args.append("--runtime-check")
        if op.get("auto_tools"):
            args.append("--auto-tools")
        return args, True
    if kind == "tool.add":
        args = ["mvp", "tool", "add", project, op["detector"], op["type"]]
        _flag(args, "--from", op.get("from"))
        _flag(args, "--from-project", op.get("from_project"))
        _flag(args, "--as", op.get("as"))
        return args, True
    if kind == "component.set":
        return ["mvp", "comp", "set", project, op["key"], str(op["value"])], True
    if kind == "route.set":
        args = ["mvp", "route", "set", project, op["slot"], op.get("endpoints", "")]
        for key, flag in (("create", "--create"), ("clear", "--clear"),
                          ("line", "--line")):
            if op.get(key):
                args.append(flag)
        _flag(args, "--points", op.get("points"))
        _flag(args, "--from-project", op.get("from_project"))
        if op.get("type") is not None:
            _flag(args, "--type", op["type"])
        return args, True
    if kind == "project.validate":
        args = ["project", "validate", project, "--strict"]
        return args, False
    if kind == "project.resources":
        return ["mvp", "resources", project], False
    raise PlanError("不支持操作: %s" % kind)


def preview(data: dict, root: Optional[Path] = None) -> dict:
    """Compile a plan and execute only its explicitly read-only checks."""
    checked = validate(data)
    if not checked["ok"]:
        return {"ok": False, "mode": "preview", "validation": checked, "operations": []}
    rows = []
    planned_projects = {
        op.get("name", checked["project"])
        for op in data["operations"]
        if op.get("op") == "project.new"
    }
    for index, op in enumerate(data["operations"]):
        args, mutating = compile_operation(op, checked["project"])
        if not mutating and op.get("project", checked["project"]) in planned_projects:
            rows.append({
                "index": index,
                "op": op["op"],
                "status": "deferred",
                "mutates_if_applied": False,
                "command": ["mvpcli", *args, "--json"],
                "executed": False,
                "reason": "目标工程由前置写操作创建；预览阶段不执行写操作，apply 后再检查",
            })
            continue
        if mutating:
            rows.append({
                "index": index,
                "op": op["op"],
                "status": "preview-only",
                "mutates_if_applied": True,
                "command": ["mvpcli", *args, "--apply"],
                "executed": False,
                "reason": "第二阶段不允许适配器写盘",
            })
            continue
        result = backend.run_readonly(args, root=root)
        rows.append({
            "index": index,
            "op": op["op"],
            "status": "checked",
            "mutates_if_applied": False,
            "command": result["command"],
            "executed": True,
            "result": result,
        })
    return {
        "ok": all(row.get("result", {"ok": True}).get("ok", True) for row in rows),
        "mode": "preview",
        "validation": checked,
        "operations": rows,
    }


def apply(data: dict, root: Optional[Path] = None, confirm: bool = False) -> dict:
    """Apply a validated plan one operation at a time after explicit confirmation.

    VisionCLI remains responsible for holder checks, backups, encoding and structural
    validation. This layer deliberately stops on the first failure and does not claim
    transaction rollback across multiple independent operations.
    """
    checked = validate(data)
    if not checked["ok"]:
        return {"ok": False, "mode": "apply", "validation": checked, "operations": []}
    if not confirm:
        return {
            "ok": False,
            "mode": "apply",
            "validation": checked,
            "operations": [],
            "error": "必须显式确认 apply；请使用 plan apply --confirm",
        }
    rows = []
    failed = False
    for index, op in enumerate(data["operations"]):
        args, mutating = compile_operation(op, checked["project"])
        if failed:
            rows.append({"index": index, "op": op["op"], "status": "skipped",
                         "executed": False, "reason": "前一个操作失败，默认停止"})
            continue
        result = (backend.run_apply(args, root=root) if mutating
                  else backend.run_readonly(args, root=root))
        row = {
            "index": index,
            "op": op["op"],
            "status": "applied" if mutating and result["ok"] else
                      ("checked" if not mutating and result["ok"] else "failed"),
            "mutates": mutating,
            "executed": True,
            "command": result["command"],
            "result": result,
        }
        rows.append(row)
        if not result["ok"]:
            failed = True
    return {
        "ok": not failed,
        "mode": "apply",
        "validation": checked,
        "operations": rows,
        "warning": "多操作计划不是跨操作事务；失败后已停止，已成功操作不会自动回滚。",
    }


def read_and_validate(path: Path) -> dict:
    data = load(path)
    result = validate(data)
    result["file"] = str(Path(path))
    return result
