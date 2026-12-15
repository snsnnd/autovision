"""Read-only MVP field-environment inventory and restore baseline.

This module intentionally has no dependency on the CLI, Hub client or a running
MVPlatform host.  It scans a complete MVP field directory (the directory that
contains ``Project/``, ``Com_dll/``, ``MVPlatform.exe`` and the runtime
dependencies), classifies every file into an explicit category and can copy a
selected subset into an isolated target directory for verification.

Security model
--------------
* Never writes to, deletes or renames anything below ``source_root``.
* Inventory paths are always relative POSIX paths below the inventory root.
* ``restore_inventory`` refuses absolute paths, drive-qualified paths, ``..``
  components and paths that resolve outside the source/target roots.
* Symbolic links are never followed.  They are skipped with a warning during
  inventory and rejected during restore.
* Existing target files are never overwritten.  An identical file is reported
  as ``already_present``; a differing file is an error.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat as stat_module
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Mapping

SCHEMA_VERSION = 1

CATEGORIES = ("project", "dependencies", "machine_config", "evidence", "unknown")
DEFAULT_RESTORE_CATEGORIES = ("project", "dependencies", "machine_config")

_HASH_CHUNK = 1024 * 1024

# Directory names (case-insensitive, non-final path component) that are
# unconditionally treated as disposable evidence.
_EVIDENCE_DIR_PARTS = frozenset({"log", "crash", "backupproject"})
_EVIDENCE_SUFFIXES = frozenset({".rar", ".log"})

# Runtime/dependency container directories.
_DEPENDENCY_DIR_PARTS = frozenset(
    {
        "com_dll",
        "com_depend",
        "uitemplate",
        "tcc",
        "lib",
        "dlls",
        "qt",
        "visioncli",
        "agenttoolkit",
        "locatorwrap",
        "pylib",
    }
)

# Dependencies matched on the file name prefix.  ``suffixes`` restricts the
# match to the given extensions; ``None`` means any extension.
_DEPENDENCY_PREFIXES: tuple[tuple[str, frozenset[str] | None], ...] = (
    ("mvp_baselib.dll", None),
    ("mvp_imgproclib.dll", None),
    ("mvp_help.chm", None),
    ("mvplatform.exe", None),
    ("mvp_console.exe", None),
    ("mvp_qapp", None),
    ("qappsimulator", None),
    ("qappscripttest", None),
    ("mvp_paratuning", None),
    ("mvpscripttest", None),
    ("mvpusermanager", None),
    ("pcplatform", None),
    ("pythonqt", None),
    ("qt", frozenset({".dll"})),
    ("python", frozenset({".dll"})),
    ("lua", None),
    ("qtlua", None),
    ("opencv", None),
    ("libtcc", None),
    ("scilexer", None),
    ("scintilla", None),
    ("imageconvert", None),
    ("libstereocamera", None),
    ("pwbase", None),
    ("pwipl", None),
    ("pwlocator", None),
    ("mvsshowaerialview", None),
    ("mvsshowaerailview", None),
    ("freeimage", None),
    ("pcph_user", None),
    ("dbghelp.dll", None),
    ("vld_x86.dll", None),
    ("libhcv.tdk", None),
    ("libid_flexrelease_x86.dll", None),
    ("wusbcam.dll", None),
    ("mvp_simple", None),
)

_MACHINE_CONFIG_DIR_PARTS = frozenset({"lic"})
_MACHINE_CONFIG_NAMES = frozenset({
    "hw_response.bin", "camdata.map", "camhcv.map", "userimages.bmp",
})
_RUNTIME_ROOT_NAMES = frozenset({
    "mvplatform.exe", "mvplatform.cfg", "mvp_baselib.dll", "mvp_imgproclib.dll",
    "mvp_qapp.exe", "mvp_qapp.dll", "mvp_qapp.cfg", "mvp_simple.exe",
})
_RUNTIME_ROLES = frozenset({"runtime", "dependencies", "unknown"})


def classify_runtime_role(rel_path: str, *, overrides: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Classify the delivery role without changing legacy inventory categories."""
    normalized = str(rel_path).replace("\\", "/")
    key = normalized.casefold()
    if overrides:
        for raw, role in overrides.items():
            if str(raw).replace("\\", "/").casefold() == key:
                if role not in _RUNTIME_ROLES:
                    raise InventoryError(f"未知 runtime role: {role!r}")
                return role, "显式规则"
    parts = tuple(p.casefold() for p in normalized.split("/") if p)
    name = parts[-1] if parts else ""
    if len(parts) == 1 and name in _RUNTIME_ROOT_NAMES:
        return "runtime", "运行时核心：根目录入口/核心库/配置"
    if any(part in {"com_dll", "com_depend"} for part in parts[:-1]):
        return "dependencies", "依赖：Com_dll/Com_depend"
    if name in _RUNTIME_ROOT_NAMES:
        return "dependencies", "依赖：非根目录运行时文件"
    if classify_relative_path(normalized)[0] == "dependencies":
        return "dependencies", "依赖：既有分类规则"
    return "unknown", "未识别 runtime role"


class InventoryError(ValueError):
    """Raised when an inventory/restore request is structurally invalid."""


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _split_relative_path(rel_path: str) -> tuple[str, ...]:
    text = str(rel_path).replace("\\", "/")
    parts = tuple(part for part in text.split("/") if part not in ("", "."))
    if not parts:
        raise InventoryError("路径为空")
    return parts


def _match_dependency(name: str, suffix: str) -> str | None:
    lower = name.lower()
    for prefix, suffixes in _DEPENDENCY_PREFIXES:
        if not lower.startswith(prefix):
            continue
        if suffixes is not None and suffix not in suffixes:
            continue
        return f"{prefix}*"
    return None


def _match_machine_config(name: str, suffix: str) -> str | None:
    lower = name.lower()
    if suffix == ".cfg":
        return "*.cfg"
    if lower.endswith("para.xml"):
        return "*Para.xml"
    if lower.startswith("configrule") and suffix == ".xml":
        return "ConfigRule*.xml"
    if lower in _MACHINE_CONFIG_NAMES:
        return name
    if lower.startswith("storage-"):
        return "storage-*"
    if lower.startswith("anchoring-"):
        return "anchoring-*"
    if lower.startswith("microsoft.dtfw") and lower.endswith(".manifest"):
        return "Microsoft.DTfW*.manifest"
    return None


def classify_relative_path(rel_path: str) -> tuple[str, str]:
    """Classify one path relative to the MVP root.

    Precedence is explicit and intentional:

    1. ``evidence``: ``Log``/``Crash``/``BackupProject`` directory components
       and ``*.rar``/``*.log`` files.  Directory evidence wins over everything
       else so that backups stored below ``Project/BackupProject`` are still
       excluded from a restore plan.
    2. ``project``: anything below the top-level ``Project/`` directory.
    3. ``dependencies``: known runtime/dependency directories and name prefixes.
    4. ``machine_config``: machine/camera/site configuration files.
    5. ``unknown``: everything else.  Files are never force-fitted into a
       category.

    Returns a ``(category, reason)`` tuple.
    """

    parts = _split_relative_path(rel_path)
    parents = tuple(part.lower() for part in parts[:-1])
    name = parts[-1]
    suffix = PurePosixPath(name).suffix.lower()

    for part in parents:
        if part in _EVIDENCE_DIR_PARTS:
            return "evidence", f"证据：目录 {part}"

    if suffix in _EVIDENCE_SUFFIXES:
        return "evidence", f"证据：扩展名 {suffix}"

    if parts[0].lower() == "project":
        return "project", "工程：Project/ 下内容"

    for part in parents:
        if part in _DEPENDENCY_DIR_PARTS:
            return "dependencies", f"依赖：目录 {part}"

    dependency = _match_dependency(name, suffix)
    if dependency is not None:
        return "dependencies", f"依赖：匹配 {dependency}"

    for part in parents:
        if part in _MACHINE_CONFIG_DIR_PARTS:
            return "machine_config", f"机器配置：目录 {part}"

    machine = _match_machine_config(name, suffix)
    if machine is not None:
        return "machine_config", f"机器配置：匹配 {machine}"

    return "unknown", "未识别"


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _warning(path: str, code: str, message: str) -> dict[str, str]:
    return {"path": path, "code": code, "message": message}


def _iter_files(
    directory: Path,
    rel_parts: tuple[str, ...],
    warnings: list[dict[str, str]],
) -> Iterator[tuple[str, Path, int]]:
    try:
        with os.scandir(directory) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name.lower())
    except OSError as exc:
        warnings.append(_warning("/".join(rel_parts), "unreadable_directory", str(exc)))
        return

    for entry in entries:
        rel_path = "/".join(rel_parts + (entry.name,))
        try:
            if entry.is_symlink():
                warnings.append(
                    _warning(rel_path, "symlink_skipped", "符号链接不跟随，已跳过")
                )
                continue
            stat = entry.stat(follow_symlinks=False)
            if getattr(stat, "st_file_attributes", 0) & stat_module.FILE_ATTRIBUTE_REPARSE_POINT:
                warnings.append(
                    _warning(rel_path, "reparse_point_skipped", "Windows 重解析点不跟随，已跳过")
                )
                continue
            if entry.is_dir(follow_symlinks=False):
                yield from _iter_files(
                    Path(entry.path), rel_parts + (entry.name,), warnings
                )
                continue
            if not entry.is_file(follow_symlinks=False):
                warnings.append(
                    _warning(rel_path, "unsupported_entry", "不是普通文件或目录")
                )
                continue
        except OSError as exc:
            warnings.append(_warning(rel_path, "unreadable_entry", str(exc)))
            continue

        yield rel_path, Path(entry.path), int(stat.st_size)


def build_inventory(
    root: str | Path,
    *,
    hash_files: bool = True,
    max_hash_bytes: int | None = None,
    role_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, read-only inventory of an MVP field directory.

    ``max_hash_bytes`` limits hashing to files at or below the given size.
    Larger files are still inventoried but receive ``sha256=None`` and
    ``hash_status="skipped_size"``.  ``None`` means no limit.
    """

    if max_hash_bytes is not None and max_hash_bytes < 0:
        raise InventoryError("max_hash_bytes 不能为负数")

    root_path = Path(root)
    if not root_path.is_dir():
        raise InventoryError(f"根目录不存在或不是目录: {root_path}")
    root_path = root_path.resolve()

    warnings: list[dict[str, str]] = []
    files: list[dict[str, Any]] = []
    category_totals: dict[str, dict[str, int]] = {
        category: {"file_count": 0, "total_size": 0, "hashed_count": 0}
        for category in CATEGORIES
    }
    role_totals: dict[str, dict[str, int]] = {
        role: {"file_count": 0, "total_size": 0, "hashed_count": 0}
        for role in _RUNTIME_ROLES
    }

    for rel_path, file_path, size in _iter_files(root_path, (), warnings):
        category, reason = classify_relative_path(rel_path)
        role, role_reason = classify_runtime_role(rel_path, overrides=role_overrides)
        sha256: str | None = None
        hash_status = "disabled"

        if hash_files:
            if max_hash_bytes is not None and size > max_hash_bytes:
                hash_status = "skipped_size"
            else:
                try:
                    sha256 = _sha256_file(file_path)
                    hash_status = "hashed"
                except OSError as exc:
                    hash_status = "error"
                    warnings.append(_warning(rel_path, "hash_failed", str(exc)))

        record: dict[str, Any] = {
            "path": rel_path,
            "size": size,
            "sha256": sha256,
            "category": category,
            "reason": reason,
            "runtime_role": role,
            "runtime_role_reason": role_reason,
            "hash_status": hash_status,
        }
        files.append(record)

        bucket = category_totals[category]
        bucket["file_count"] += 1
        bucket["total_size"] += size
        if sha256 is not None:
            bucket["hashed_count"] += 1
        role_bucket = role_totals[role]
        role_bucket["file_count"] += 1
        role_bucket["total_size"] += size
        if sha256 is not None:
            role_bucket["hashed_count"] += 1

    files.sort(key=lambda item: item["path"].lower())

    totals = {
        "file_count": len(files),
        "total_size": sum(item["size"] for item in files),
        "hashed_count": sum(1 for item in files if item["sha256"] is not None),
        "hash_skipped_count": sum(
            1 for item in files if item["hash_status"] == "skipped_size"
        ),
        "warning_count": len(warnings),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "root": str(root_path),
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "hash_files": bool(hash_files),
        "max_hash_bytes": max_hash_bytes,
        "totals": totals,
        "categories": category_totals,
        "runtime_roles": role_totals,
        "files": files,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Restore planning
# ---------------------------------------------------------------------------


def _normalize_categories(categories: str | Iterable[str] | None) -> tuple[str, ...]:
    if categories is None:
        return DEFAULT_RESTORE_CATEGORIES
    if isinstance(categories, str):
        raw: tuple[str, ...] = (categories,)
    else:
        raw = tuple(categories)
    normalized: list[str] = []
    for category in raw:
        value = str(category).strip()
        if value not in CATEGORIES:
            raise InventoryError(
                f"未知类别 {value!r}，可选: {', '.join(CATEGORIES)}"
            )
        if value not in normalized:
            normalized.append(value)
    if not normalized:
        raise InventoryError("categories 不能为空")
    return tuple(normalized)


def _validate_inventory(inventory: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(inventory, dict):
        raise InventoryError("inventory 必须是 dict")
    version = inventory.get("schema_version")
    if version != SCHEMA_VERSION:
        raise InventoryError(
            f"inventory schema_version 不支持（期望 {SCHEMA_VERSION}，实际 {version!r}）"
        )
    files = inventory.get("files")
    if not isinstance(files, list):
        raise InventoryError("inventory.files 必须是列表")
    return files


def plan_restore(
    inventory: dict[str, Any],
    categories: str | Iterable[str] | None = None,
) -> dict[str, Any]:
    """Summarise which inventory entries a restore would copy.

    ``evidence`` is excluded by default; ``unknown`` is never copied unless it
    is explicitly requested and is always reported separately.
    """

    selected_categories = _normalize_categories(categories)
    files = _validate_inventory(inventory)

    selected: list[dict[str, Any]] = []
    excluded_by_category: dict[str, dict[str, int]] = {
        category: {"file_count": 0, "total_size": 0} for category in CATEGORIES
    }
    by_category: dict[str, dict[str, int]] = {
        category: {"file_count": 0, "total_size": 0, "hashed_count": 0}
        for category in CATEGORIES
    }
    unknown: list[dict[str, Any]] = []

    for item in files:
        if not isinstance(item, dict):
            raise InventoryError("inventory.files 中存在非 dict 条目")
        path = item.get("path")
        if not isinstance(path, str):
            raise InventoryError("inventory.files 条目缺少 path")
        category = item.get("category", "unknown")
        if category not in CATEGORIES:
            category = "unknown"
        size = int(item.get("size") or 0)
        sha256 = item.get("sha256")

        by_category[category]["file_count"] += 1
        by_category[category]["total_size"] += size
        if sha256:
            by_category[category]["hashed_count"] += 1

        if category == "unknown":
            unknown.append({"path": path, "size": size, "category": "unknown"})

        if category in selected_categories:
            selected.append(
                {
                    "path": path,
                    "size": size,
                    "sha256": sha256,
                    "category": category,
                }
            )
        else:
            excluded_by_category[category]["file_count"] += 1
            excluded_by_category[category]["total_size"] += size

    selected_total = sum(item["size"] for item in selected)
    return {
        "schema_version": SCHEMA_VERSION,
        "categories": list(selected_categories),
        "totals": {
            "selected_file_count": len(selected),
            "selected_total_size": selected_total,
            "excluded_file_count": sum(
                bucket["file_count"] for bucket in excluded_by_category.values()
            ),
            "excluded_total_size": sum(
                bucket["total_size"] for bucket in excluded_by_category.values()
            ),
            "unknown_file_count": len(unknown),
            "unknown_total_size": sum(item["size"] for item in unknown),
            "unhashed_selected_count": sum(
                1 for item in selected if not item["sha256"]
            ),
        },
        "by_category": by_category,
        "excluded_by_category": excluded_by_category,
        "selected_files": selected,
        "unknown": unknown,
    }


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def _within(child: Path, parent: Path) -> bool:
    try:
        common = os.path.commonpath([os.fspath(child), os.fspath(parent)])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(os.fspath(parent))


def _safe_relative_parts(raw_path: str) -> tuple[str, ...]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise InventoryError("路径不能为空")
    if "\x00" in raw_path:
        raise InventoryError("路径包含 NUL 字符")
    text = raw_path.replace("\\", "/")
    if text.startswith("/"):
        raise InventoryError(f"拒绝绝对路径: {raw_path!r}")
    if re.match(r"^[A-Za-z]:", text):
        raise InventoryError(f"拒绝盘符路径: {raw_path!r}")

    pure = PurePosixPath(text)
    if pure.is_absolute():
        raise InventoryError(f"拒绝绝对路径: {raw_path!r}")

    parts = pure.parts
    if not parts:
        raise InventoryError(f"路径为空: {raw_path!r}")
    for part in parts:
        if part == "..":
            raise InventoryError(f"拒绝路径穿越: {raw_path!r}")
        if part in ("", "."):
            raise InventoryError(f"拒绝非规范路径: {raw_path!r}")
        if ":" in part:
            raise InventoryError(f"拒绝含冒号路径: {raw_path!r}")
        # Windows strips trailing dots/spaces; reject them so the validated
        # path cannot resolve to a different name on disk.
        if part.rstrip(" .") != part:
            raise InventoryError(f"拒绝可疑路径分量: {raw_path!r}")
    return tuple(parts)


def _prepare_roots(
    source_root: str | Path, target_dir: str | Path
) -> tuple[Path, Path]:
    source = Path(source_root)
    if not source.is_dir():
        raise InventoryError(f"source_root 不存在或不是目录: {source}")
    source = source.resolve()

    raw_target = Path(target_dir)
    if raw_target.is_symlink():
        raise InventoryError(f"target_dir 不能是符号链接: {raw_target}")
    target = raw_target.resolve()
    if target.exists() and not target.is_dir():
        raise InventoryError(f"target_dir 已存在且不是目录: {target}")

    if target == source or _within(target, source) or _within(source, target):
        raise InventoryError("target_dir 必须与 source_root 隔离，不能互相包含")
    return source, target


def _existing_target_matches(path: Path, source_sha: str | None) -> bool | None:
    """Return True/False for an existing regular file, ``None`` if it is not one."""

    if path.is_symlink() or not path.is_file():
        return None
    if source_sha is None:
        return False
    try:
        return _sha256_file(path) == source_sha
    except OSError:
        return False


def restore_inventory(
    source_root: str | Path,
    inventory: dict[str, Any],
    target_dir: str | Path,
    *,
    categories: str | Iterable[str] | None = None,
    dry_run: bool = True,
    verify_hashes: bool = True,
) -> dict[str, Any]:
    """Copy selected inventory files into an isolated ``target_dir``.

    The default is a dry run.  The source tree is never modified.  Files are
    written with exclusive creation; an existing target file is reported as
    ``already_present`` when identical and as an error otherwise.  SHA-256 is
    verified before and after copying whenever the inventory carries a digest.
    """

    source, target = _prepare_roots(source_root, target_dir)
    plan = plan_restore(inventory, categories)

    would_copy: list[dict[str, Any]] = []
    copied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    verified_count = 0
    unverified_count = 0

    for item in plan["selected_files"]:
        rel_path = item["path"]
        expected_sha = item.get("sha256")
        try:
            parts = _safe_relative_parts(rel_path)
        except InventoryError as exc:
            errors.append({"path": rel_path, "error": "path_traversal", "message": str(exc)})
            continue

        source_path = source.joinpath(*parts)
        if source_path.is_symlink():
            errors.append(
                {"path": rel_path, "error": "source_symlink", "message": "源路径是符号链接"}
            )
            continue
        try:
            resolved_source = source_path.resolve()
        except OSError as exc:
            errors.append({"path": rel_path, "error": "unresolvable_source", "message": str(exc)})
            continue
        if not _within(resolved_source, source):
            errors.append(
                {"path": rel_path, "error": "source_escape", "message": "源路径解析后越出 source_root"}
            )
            continue
        if not source_path.is_file():
            errors.append(
                {"path": rel_path, "error": "missing_source", "message": "源文件不存在"}
            )
            continue

        source_sha = expected_sha
        if verify_hashes and expected_sha:
            try:
                actual_sha = _sha256_file(source_path)
            except OSError as exc:
                errors.append(
                    {"path": rel_path, "error": "unreadable_source", "message": str(exc)}
                )
                continue
            if actual_sha != expected_sha:
                errors.append(
                    {
                        "path": rel_path,
                        "error": "hash_mismatch",
                        "message": "源文件 SHA-256 与 inventory 不一致",
                    }
                )
                continue
            source_sha = actual_sha

        destination = target.joinpath(*parts)
        if not _within(destination, target):
            errors.append(
                {"path": rel_path, "error": "target_escape", "message": "目标路径越出 target_dir"}
            )
            continue

        if destination.exists() or destination.is_symlink():
            matched = _existing_target_matches(destination, source_sha)
            if matched is None:
                errors.append(
                    {"path": rel_path, "error": "target_conflict", "message": "目标路径不是普通文件"}
                )
            elif matched:
                skipped.append({"path": rel_path, "reason": "already_present"})
            else:
                errors.append(
                    {
                        "path": rel_path,
                        "error": "target_exists",
                        "message": "目标文件已存在且内容不同，拒绝覆盖",
                    }
                )
            continue

        entry = {
            "path": rel_path,
            "size": int(item.get("size") or 0),
            "sha256": source_sha,
            "verified": bool(verify_hashes and source_sha),
        }

        if dry_run:
            would_copy.append(entry)
            if entry["verified"]:
                verified_count += 1
            else:
                unverified_count += 1
            continue

        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with source_path.open("rb") as src_handle, destination.open("xb") as dst_handle:
                shutil.copyfileobj(src_handle, dst_handle, _HASH_CHUNK)
        except FileExistsError:
            errors.append(
                {
                    "path": rel_path,
                    "error": "target_exists",
                    "message": "目标文件在复制期间出现，拒绝覆盖",
                }
            )
            continue
        except OSError as exc:
            if destination.exists() and not destination.is_symlink():
                try:
                    destination.unlink()
                except OSError:
                    pass
            errors.append({"path": rel_path, "error": "copy_failed", "message": str(exc)})
            continue

        if entry["verified"]:
            try:
                copied_sha = _sha256_file(destination)
            except OSError as exc:
                copied_sha = None
                errors.append(
                    {"path": rel_path, "error": "verify_failed", "message": str(exc)}
                )
            if copied_sha is not None and copied_sha != source_sha:
                try:
                    destination.unlink()
                except OSError:
                    pass
                errors.append(
                    {
                        "path": rel_path,
                        "error": "copy_hash_mismatch",
                        "message": "复制后 SHA-256 校验失败，已移除该副本",
                    }
                )
                continue
            verified_count += 1
        else:
            unverified_count += 1

        try:
            stat = source_path.stat()
            os.utime(destination, (stat.st_atime, stat.st_mtime))
        except OSError:
            pass
        copied.append(entry)

    return {
        "schema_version": SCHEMA_VERSION,
        "dry_run": bool(dry_run),
        "source_root": str(source),
        "target_dir": str(target),
        "categories": plan["categories"],
        "totals": {
            "selected_file_count": plan["totals"]["selected_file_count"],
            "selected_total_size": plan["totals"]["selected_total_size"],
            "would_copy_count": len(would_copy),
            "copied_count": len(copied),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "verified_count": verified_count,
            "unverified_count": unverified_count,
        },
        "would_copy": would_copy,
        "copied": copied,
        "skipped": skipped,
        "errors": errors,
        "unknown": plan["unknown"],
    }


__all__ = [
    "CATEGORIES",
    "DEFAULT_RESTORE_CATEGORIES",
    "SCHEMA_VERSION",
    "InventoryError",
    "build_inventory",
    "classify_relative_path",
    "classify_runtime_role",
    "plan_restore",
    "restore_inventory",
]
