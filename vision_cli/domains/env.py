"""Read-only environment inventory and isolated restore adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError
from .. import env_snapshot


def _load_inventory(path: str) -> dict[str, Any]:
    source = Path(path)
    if not source.is_file():
        raise UsageError(f"环境 inventory 不存在: {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"读取环境 inventory 失败: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError("环境 inventory 必须是 JSON 对象")
    return data


def _load_role_overrides(path: str | None) -> dict[str, str] | None:
    if not path:
        return None
    source = Path(path)
    if not source.is_file():
        raise UsageError(f"runtime role 覆盖文件不存在: {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"读取 runtime role 覆盖失败: {exc}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in data.items()
    ):
        raise UsageError("runtime role 覆盖必须是 JSON 对象：相对路径到 runtime/dependencies/unknown")
    return data


def env_inventory(
    cfg: RuntimeConfig,
    root: str,
    *,
    hash_files: bool = True,
    max_hash_bytes: int | None = None,
    role_overrides: dict[str, str] | None = None,
) -> CommandResult:
    """Scan one MVP deployment root and return a categorized file inventory."""
    target = Path(root).resolve()
    if not target.is_dir():
        raise UsageError(f"环境根目录不存在或不是目录: {target}")
    data = env_snapshot.build_inventory(
        target, hash_files=hash_files, max_hash_bytes=max_hash_bytes,
        role_overrides=role_overrides,
    )
    totals = data["totals"]
    lines = [
        f"环境: {target}",
        f"文件: {totals['file_count']}，大小: {totals['total_size']} bytes",
    ]
    for name, row in sorted(data["categories"].items()):
        lines.append(f"  {name}: {row['file_count']} files / {row['total_size']} bytes")
    return CommandResult(data=data, text="\n".join(lines))


def env_plan(
    cfg: RuntimeConfig,
    inventory_file: str,
    *,
    categories: list[str] | None = None,
) -> CommandResult:
    """Return a restore plan without writing anything."""
    inventory = _load_inventory(inventory_file)
    plan = env_snapshot.plan_restore(inventory, categories=categories)
    return CommandResult(
        data=plan,
        text=(
            f"恢复计划: {plan['totals']['selected_file_count']} files / "
            f"{plan['totals']['selected_total_size']} bytes；"
            f"排除 evidence/unknown 等 {plan['totals']['excluded_file_count']} files"
        ),
    )


def env_restore(
    cfg: RuntimeConfig,
    inventory_file: str,
    target: str,
    *,
    categories: list[str] | None = None,
    apply: bool = False,
    verify_hashes: bool = True,
) -> CommandResult:
    """Dry-run by default; `--apply` copies selected categories into an isolated target."""
    inventory = _load_inventory(inventory_file)
    result = env_snapshot.restore_inventory(
        inventory.get("root") or "",
        inventory,
        target,
        categories=categories,
        dry_run=not apply,
        verify_hashes=verify_hashes,
    )
    copied = len(result.get("copied") or [])
    would_copy = len(result.get("would_copy") or [])
    errors = result.get("errors") or []
    ok = not errors
    data = dict(result)
    data.update({
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply and ok else "previewed",
        "persisted_to_disk": bool(apply and ok),
    })
    text = (
        f"{'已恢复' if apply else '预览恢复'}: {copied if apply else would_copy} files"
        + (f"，错误 {len(errors)}" if errors else "")
    )
    return CommandResult(
        data=data,
        text=text,
        returncode=4 if errors else 0,
        phase="validation" if errors else "ok",
        error="恢复目标存在冲突或哈希校验失败" if errors else None,
    )
