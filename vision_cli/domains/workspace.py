"""Workspace CLI adapter; all materialization belongs to vision_cli.workspace.

workspace_store is accepted as a compatibility import path with the same public
API. Missing/broken cores fail closed; no duplicate copy implementation lives in
the CLI. This module owns only CLI paths, JSON receipts, and holder checks.
"""

from __future__ import annotations

import importlib
import json
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from .. import xml_store as xs
from ..config import DEFAULT_BIN_DIR, RuntimeConfig
from ..envelope import CommandResult
from ..errors import ConflictError, RuntimeFailure, UsageError, ValidationError

CORE_FUNCTIONS = ("build_workspace_manifest", "plan_workspace", "create_workspace", "verify_workspace")
METADATA_DIR = ".workspace"


def _core():
    for name in ("vision_cli.workspace", "vision_cli.workspace_store"):
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise RuntimeFailure(f"Workspace 核心依赖缺失: {exc}") from exc
            continue
        if (getattr(module, "SCHEMA_VERSION", None) != 1
                or not isinstance(getattr(module, "WorkspaceError", None), type)
                or not issubclass(module.WorkspaceError, Exception)
                or any(not callable(getattr(module, key, None)) for key in CORE_FUNCTIONS)):
            raise RuntimeFailure(f"{name} 未实现 Workspace v1 build/plan/create/verify API")
        return module, name.rsplit(".", 1)[-1]
    raise RuntimeFailure("Workspace 核心不可用；需要 vision_cli.workspace（兼容路径 vision_cli.workspace_store）")


def _within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _checked_path(path: Path) -> Path:
    """Do not let resolve() hide an existing junction or symbolic link."""
    absolute = path.absolute()
    for part in (*reversed(absolute.parents), absolute):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValidationError(f"工作区不支持符号链接或 reparse point: {part}")
    return absolute.resolve()


def _paths(cfg: RuntimeConfig, args) -> tuple[Path, Path | None]:
    name = args.name
    if not re.fullmatch(r"[\w-][\w.-]{0,79}", name) or name.endswith(".") or ".." in name:
        raise UsageError("工作区名称须为 1–80 个字母、数字、下划线、点或连字符，不能含路径或 ..")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}
    if name.split(".")[0].upper() in reserved:
        raise UsageError("工作区名称不能使用 Windows 保留设备名")
    root = Path(args.root) if args.root else cfg.state_dir / "workspaces"
    path = _checked_path(root / name)
    if any(_within(path, protected.resolve()) for protected in (DEFAULT_BIN_DIR, cfg.bin_dir)):
        raise UsageError("工作区必须位于安装目录/bin-dir 之外的隔离目录")
    source_arg = getattr(args, "source", None)
    source = _checked_path(Path(source_arg)) if source_arg else None
    if source is not None:
        if not source.is_dir():
            raise UsageError(f"源目录不存在或不是目录: {source}")
        if _within(path, source) or _within(source, path):
            raise UsageError("源目录与工作区目标不能相同或互相包含")
    return path, source


def _read_json(path: Path, *, usage: bool = False) -> dict:
    error_type = UsageError if usage else ValidationError
    try:
        value = json.loads(_checked_path(path).read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise error_type(f"不是有效的 UTF-8 JSON: {path}") from exc
    if not isinstance(value, dict):
        raise error_type(f"JSON 必须为对象: {path}")
    return value


def _call(core, method: str, *args, error_type=UsageError, **kwargs) -> dict:
    try:
        data = getattr(core, method)(*args, **kwargs)
    except core.WorkspaceError as exc:
        raise error_type(str(exc)) from exc
    if not isinstance(data, Mapping):
        raise RuntimeFailure(f"Workspace 核心 {method} 必须返回 mapping")
    return dict(data)


def _manifest(core, args, source: Path | None) -> dict:
    inventory_arg = getattr(args, "inventory", None)
    if source is None and not inventory_arg:
        raise UsageError("必须提供 --source split 源目录或 --inventory JSON")
    inventory = _read_json(Path(inventory_arg), usage=True) if inventory_arg else None
    environment_arg = getattr(args, "environment", None)
    environment = _read_json(Path(environment_arg), usage=True) if environment_arg else None
    kwargs = {"inventory": inventory, "categories": getattr(args, "categories", None)}
    if environment is not None:
        kwargs["environment"] = environment
    return _call(core, "build_workspace_manifest", source, **kwargs)


def _receipt(data: dict, backend: str, *, applied: bool = False) -> CommandResult:
    data.update(backend=backend, applied=applied, persisted_to_disk=applied,
                effect_tier="applied_to_disk" if applied else "previewed",
                hub_connected=False, host_activated=False)
    return CommandResult(data=data, text=json.dumps(data, ensure_ascii=False, indent=2))


def _plan(core, manifest: dict, path: Path) -> dict:
    data = _call(core, "plan_workspace", manifest, path)
    if data.get("ok") is not True:
        raise ConflictError("工作区计划预检失败；不会覆盖不同内容", details=data)
    return data


def workspace_plan(cfg: RuntimeConfig, args) -> CommandResult:
    if not args.source and not args.inventory:
        raise UsageError("必须提供 --source split 源目录或 --inventory JSON")
    path, source = _paths(cfg, args)
    core, backend = _core()
    data = _plan(core, _manifest(core, args, source), path)
    data["holders"] = xs.holder_names()
    return _receipt(data, backend)


def workspace_create(cfg: RuntimeConfig, args) -> CommandResult:
    if not args.apply:
        # Preview NEVER invokes core.create; --apply is a hard CLI write gate.
        return workspace_plan(cfg, args)
    if not args.source and not args.inventory:
        raise UsageError("必须提供 --source split 源目录或 --inventory JSON")
    path, source = _paths(cfg, args)
    core, backend = _core()
    manifest = _manifest(core, args, source)
    _plan(core, manifest, path)
    xs.assert_no_holders()
    try:
        data = _call(core, "create_workspace", manifest, path, apply=True, error_type=ConflictError)
    except (ConflictError, RuntimeFailure, OSError) as exc:
        # Core metadata may already have been written before an exceptional
        # failure. Preserve evidence and conservatively flag possible partial
        # work rather than returning an unqualified retryable filesystem error.
        if (path / METADATA_DIR).exists():
            details = {"target_dir": str(path), **getattr(exc, "details", {})}
            error_type = type(exc) if isinstance(exc, (ConflictError, RuntimeFailure)) else RuntimeFailure
            raise error_type(str(exc), details=details, partial=True) from exc
        raise
    if data.get("ok") is not True:
        partial = data.get("state") is not None or bool(data.get("copied"))
        error_type = ValidationError if partial else ConflictError
        raise error_type("工作区创建未完成", details=data, partial=partial)
    try:
        verification = _call(core, "verify_workspace", path, apply=False, error_type=ValidationError)
        if verification.get("ok") is not True:
            raise ValidationError("工作区写后复检失败", details=verification)
    except (ValidationError, RuntimeFailure, OSError) as exc:
        raise ValidationError("工作区创建后复检失败", details={"target_dir": str(path), "applied": True},
                              partial=True) from exc
    data["verification"] = verification
    data["verification_scope"] = "manifest_listed_files"
    return _receipt(data, backend, applied=True)


def workspace_verify(cfg: RuntimeConfig, args) -> CommandResult:
    path, _ = _paths(cfg, args)
    core, backend = _core()
    data = _call(core, "verify_workspace", path, apply=False, error_type=ValidationError)
    if data.get("ok") is not True:
        raise ValidationError("工作区完整性校验失败", details=data)
    data["verification_scope"] = "manifest_listed_files"
    return _receipt(data, backend)


def workspace_status(cfg: RuntimeConfig, args) -> CommandResult:
    path, _ = _paths(cfg, args)
    # No core status API exists. Read its PUBLIC metadata format, never invoke
    # verify(apply=True), source scans, network, or host activation for status.
    data = {"path": str(path), "exists": path.exists(), "managed": False,
            "integrity_checked": False, "state": "missing" if not path.exists() else "unmanaged"}
    if path.exists():
        if not path.is_dir():
            raise ValidationError(f"工作区路径不是目录: {path}")
        meta = _checked_path(path / METADATA_DIR)
        if meta.exists():
            if not meta.is_dir():
                raise ValidationError(f"工作区元数据路径不是目录: {meta}")
            manifest_path = meta / "manifest.json"
            data["state"] = "partial"
            if manifest_path.exists():
                manifest = _read_json(manifest_path)
                if (manifest.get("schema_version") != 1 or manifest.get("kind") != "vision-workspace"
                        or not isinstance(manifest.get("files"), list)
                        or not isinstance(manifest.get("manifest_id"), str)):
                    raise ValidationError("不支持的 Workspace 清单元数据")
                data.update(managed=True, state="unverified", schema_version=1,
                            manifest_id=manifest["manifest_id"], file_count=len(manifest["files"]),
                            categories=manifest.get("categories", []))
                state_path = meta / "state.json"
                if state_path.exists():
                    recorded = _read_json(state_path)
                    if recorded.get("schema_version") != 1 or recorded.get("manifest_id") != manifest["manifest_id"]:
                        raise ValidationError("工作区 state 与 manifest 不一致")
                    data["recorded_status"] = recorded.get("status")
    return _receipt(data, "workspace_metadata")
