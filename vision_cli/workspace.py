"""Local, standard-library-only Workspace v1 materialization.

No CLI, Harness, Hub or host dependency. Manifests are JSON values, not commands.
All writes require ``apply=True`` and are confined to an isolated target tree.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
CATEGORIES = ("project", "dependencies", "machine_config", "evidence", "unknown")
DEFAULT_CATEGORIES = ("project", "dependencies", "machine_config")
METADATA_DIR = ".workspace"
# Only immutable-by-contract runtime payloads may share storage with the source.
# Project XML/companion files and evidence must stay independent copies so a
# tune run can never mutate the source project or its audit trail.
HARDLINK_CATEGORIES = frozenset({"dependencies", "machine_config", "unknown"})
LINK_MODES = ("copy", "hardlink")
_CHUNK = 1024 * 1024


class WorkspaceError(ValueError):
    """Invalid, unsafe or conflicting Workspace request."""


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _link_mode(raw: Any) -> str:
    """Validate an execution policy; ``None`` means the backward-compatible copy mode."""
    if raw is None:
        return "copy"
    if not isinstance(raw, str) or raw not in LINK_MODES:
        raise WorkspaceError(f"link_mode must be one of {LINK_MODES}")
    return raw


def _matches(path: Path, item: Mapping[str, Any]) -> bool:
    try:
        return (path.is_file() and path.stat().st_size == item["size"]
                and _hash(path) == item["sha256"])
    except OSError:
        return False


def _device(path: Path) -> int | None:
    try:
        return path.stat().st_dev
    except OSError:
        return None


def _same_volume(source: Path, destination: Path) -> bool:
    """Best-effort same-volume check; unknown devices still attempt the link.

    Some platforms report ``st_dev == 0`` for every file, so an inconclusive
    check must not silently disable hardlinks. A real cross-volume link attempt
    then fails and falls back to copy in :func:`create_workspace`.
    """
    source_device = _device(source)
    if source_device is None:
        return False
    parent = destination.parent
    while True:
        device = _device(parent) if parent.exists() else None
        if device is not None:
            return device == source_device
        if parent == parent.parent:
            return False
        parent = parent.parent


def _same_file(left: Path, right: Path) -> bool:
    """Confirm the destination is a hardlink of the source when the OS can tell."""
    try:
        return os.path.samefile(left, right)
    except (AttributeError, OSError):
        return True


def _planned_action(item: Mapping[str, Any], mode: str, source: Path, destination: Path) -> str:
    if mode != "hardlink" or item.get("category") not in HARDLINK_CATEGORIES:
        return "copy"
    # Never hardlink project/evidence files even if a manifest is hand-edited;
    # the category check above is authoritative and this is defense in depth.
    if item.get("category") == "project":
        return "copy"
    if not _same_volume(source, destination):
        return "copy"
    return "hardlink"


def _relative(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        raise WorkspaceError("Relative path must be a nonempty string")
    text = raw.replace("\\", "/")
    parts = text.split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.rstrip(" .") != part
                or any(ord(c) < 32 or c in ':<>\"|?*' for c in part)
                or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", part.split(".")[0])):
            raise WorkspaceError(f"Unsafe relative path: {raw!r}")
    return "/".join(parts)


def _within(child: Path, parent: Path) -> bool:
    # Case-insensitive even on POSIX so portable manifests cannot alias on Windows.
    c, p = (str(v).replace("\\", "/").casefold().rstrip("/") for v in (child, parent))
    return c == p or c.startswith(p + "/")


def _overlap(left: Path, right: Path) -> bool:
    return _within(left, right) or _within(right, left)


def _checked(raw: str | Path) -> Path:
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise WorkspaceError("Root must be a nonempty filesystem path")
    # Inspect before resolve(): resolution must not hide a symlink/junction.
    path = Path(os.path.abspath(raw))
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise WorkspaceError(f"Symlink/reparse point is not allowed: {part}")
    return path.resolve()


def _guard_protected(path: Path) -> None:
    # Both native Windows and WSL spellings; never probe the protected tree.
    text = str(path).replace("\\", "/").casefold().rstrip("/")
    for protected in ("d:/vision_work/bin_win64", "/mnt/d/vision_work/bin_win64"):
        if text == protected or text.startswith(protected + "/") or protected.startswith(text + "/"):
            raise WorkspaceError("Workspace roots must not overlap the protected bin_win64 tree")


def _root(raw: str | Path, *, must_exist: bool = False) -> Path:
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise WorkspaceError("Root must be a nonempty filesystem path")
    # Check lexical spelling before any filesystem inspection.
    _guard_protected(Path(os.path.abspath(raw)))
    path = _checked(raw)
    _guard_protected(path)
    if (must_exist and not path.is_dir()) or (path.exists() and not path.is_dir()):
        raise WorkspaceError(f"Root is not a directory: {path}")
    return path


def _under(root: Path, relative: str) -> Path:
    path = _checked(root.joinpath(*_relative(relative).split("/")))
    if not _within(path, root):
        raise WorkspaceError(f"Path escapes root: {relative}")
    return path


def _categories(raw: str | Iterable[str] | None) -> list[str]:
    try:
        values = DEFAULT_CATEGORIES if raw is None else ((raw,) if isinstance(raw, str) else tuple(raw))
    except TypeError as exc:
        raise WorkspaceError("Categories must be a string or iterable of strings") from exc
    if not values or any(not isinstance(v, str) or v not in CATEGORIES for v in values):
        raise WorkspaceError(f"Categories must be selected from {CATEGORIES}")
    return [v for v in CATEGORIES if v in values]


def _delivery_id(manifest: Mapping[str, Any]) -> str:
    """Stable content identity independent of local source paths."""
    payload = {
        "schema_version": manifest.get("schema_version"),
        "kind": manifest.get("kind"),
        "categories": manifest.get("categories"),
        "environment": manifest.get("environment", {}),
        "files": [
            {key: item[key] for key in ("category", "path", "size", "sha256")}
            for item in manifest.get("files", [])
        ],
    }
    return hashlib.sha256(_json_bytes(payload)).hexdigest()


def _manifest_id(manifest: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in manifest.items() if k != "manifest_id"}
    return hashlib.sha256(_json_bytes(payload)).hexdigest()


def _environment_preflight(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Static delivery checks; never starts a host or installs anything."""
    env = manifest.get("environment") or {}
    if not isinstance(env, Mapping) or not env:
        return {"status": "not_declared", "ok": None, "runtime_ready": None,
                "checks": [], "reason": "environment declaration is absent"}
    records = {str(item.get("path", "")).casefold(): item for item in manifest.get("files", [])
               if isinstance(item, Mapping)}
    checks: list[dict[str, Any]] = []
    entry = env.get("runtime_entry", env.get("entry"))
    if entry is not None:
        if not isinstance(entry, str) or not entry or Path(entry).is_absolute() or ".." in Path(entry).parts:
            checks.append({"name": "runtime_entry", "ok": False, "reason": "invalid relative entry"})
        else:
            key = entry.replace("\\", "/").casefold()
            checks.append({"name": "runtime_entry", "value": entry, "ok": key in records,
                           "reason": None if key in records else "not listed in manifest"})
    required = env.get("required_files", [])
    if required is not None and (not isinstance(required, list) or any(not isinstance(v, str) for v in required)):
        checks.append({"name": "required_files", "ok": False, "reason": "must be a list of paths"})
    else:
        missing = [v for v in required if v.replace("\\", "/").casefold() not in records]
        checks.append({"name": "required_files", "ok": not missing, "missing": missing})
    declared_arch = env.get("architecture", env.get("arch"))
    if declared_arch is not None:
        actual = platform.machine().lower()
        aliases = {"x64": {"x64", "amd64"}, "amd64": {"x64", "amd64"},
                   "x86": {"x86", "i386", "i686"}, "arm64": {"arm64", "aarch64"}}
        expected = str(declared_arch).strip().lower()
        compatible = actual in aliases.get(expected, {expected})
        checks.append({"name": "architecture", "declared": declared_arch,
                       "actual": platform.machine(), "ok": compatible})
    failed = [item for item in checks if item.get("ok") is False]
    return {"status": "passed" if not failed else "failed", "ok": not failed,
            "runtime_ready": False if failed else None, "checks": checks}


def _validate_manifest(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise WorkspaceError("Manifest must be an object")
    try:
        manifest = json.loads(json.dumps(dict(value)))
    except (TypeError, ValueError) as exc:
        raise WorkspaceError("Manifest must contain JSON values") from exc
    if manifest.get("schema_version") != SCHEMA_VERSION or manifest.get("kind") != "vision-workspace":
        raise WorkspaceError("Unsupported workspace manifest")
    if not isinstance(manifest.get("environment", {}), dict):
        raise WorkspaceError("Manifest environment must be an object")
    if "link_mode" in manifest and manifest["link_mode"] not in LINK_MODES:
        raise WorkspaceError(f"Manifest link_mode must be one of {LINK_MODES}")
    if "delivery_id" in manifest and (not isinstance(manifest.get("delivery_id"), str)
            or not re.fullmatch("[0-9a-f]{64}", manifest["delivery_id"])):
        raise WorkspaceError("Manifest delivery_id must be a lowercase SHA-256")
    sources, files = manifest.get("sources"), manifest.get("files")
    if not isinstance(sources, dict) or not sources or not isinstance(files, list):
        raise WorkspaceError("Manifest needs sources and files")
    for category, root in sources.items():
        if category not in CATEGORIES or not isinstance(root, str) or not Path(root).is_absolute():
            raise WorkspaceError("Manifest source roots must be absolute and categorized")
    boundaries = manifest.get("source_roots")
    if (not isinstance(boundaries, list) or not boundaries
            or any(not isinstance(r, str) or not Path(r).is_absolute() for r in boundaries)
            or any(not any(_within(Path(s), Path(r)) for r in boundaries) for s in sources.values())):
        raise WorkspaceError("Manifest needs absolute source boundary roots")
    selected = manifest.get("categories")
    if not isinstance(selected, list) or selected != _categories(selected):
        raise WorkspaceError("Manifest categories must be canonical")
    seen: set[str] = set()
    for item in files:
        if (not isinstance(item, dict) or not isinstance(item.get("category"), str)
                or item["category"] not in sources or item["category"] not in selected):
            raise WorkspaceError("Invalid manifest file category")
        rel = _relative(item.get("path"))
        _relative(item.get("source_path"))
        if rel != item["path"] or rel.split("/")[0].casefold() == METADATA_DIR:
            raise WorkspaceError("Noncanonical or reserved destination path")
        key = rel.casefold()
        if key in seen:
            raise WorkspaceError(f"Duplicate/case-colliding destination: {rel}")
        seen.add(key)
        if type(item.get("size")) is not int or item["size"] < 0:
            raise WorkspaceError("Manifest file size must be a nonnegative integer")
        if not isinstance(item.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"]):
            raise WorkspaceError("Every manifest file needs a lowercase SHA-256")
    for key in seen:
        parts = key.split("/")
        if any("/".join(parts[:i]) in seen for i in range(1, len(parts))):
            raise WorkspaceError(f"File/directory destination collision: {key}")
    if manifest.get("manifest_id") != _manifest_id(manifest):
        raise WorkspaceError("Manifest ID does not match content")
    return manifest


def _scan(root: Path) -> Iterable[str]:
    for entry in sorted(root.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
        checked = _checked(entry)
        if checked.is_dir():
            for relative in _scan(checked):
                yield entry.name + "/" + relative
        elif checked.is_file():
            yield entry.name
        else:
            raise WorkspaceError(f"Not a regular file or directory: {entry}")


def build_workspace_manifest(
    source_root: str | Path | None = None,
    *,
    inventory: Mapping[str, Any] | None = None,
    directories: Mapping[str, str | Path] | None = None,
    categories: str | Iterable[str] | None = None,
    environment: Mapping[str, Any] | None = None,
    link_mode: str | None = None,
) -> dict[str, Any]:
    """Build a fully hashed manifest from split category directories or inventory.

    Split layout: ``source_root/<category>/<original runtime relative path>``.
    Alternatively pass explicit ``directories={category: root}``. Inventory uses
    the ``env_snapshot.build_inventory`` v1 JSON shape and its original layout;
    ``source_root`` may explicitly relocate its root. No source is ever changed.
    Missing inventory hashes are computed, present hashes/sizes must match.
    """
    selected = _categories(categories)
    if environment is not None:
        try:
            environment = json.loads(json.dumps(dict(environment)))
        except (TypeError, ValueError) as exc:
            raise WorkspaceError("Environment declaration must contain JSON values") from exc
    else:
        environment = {}

    sources: dict[str, str] = {}
    boundaries: list[str] = []
    records: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    warnings: list[Any] = []

    def add(category: str, root: Path, raw_path: str, expected: Mapping[str, Any] | None = None) -> None:
        relative = _relative(raw_path)
        if category not in selected:
            excluded.append({"path": relative, "category": category})
            return
        path = _under(root, relative)
        if not path.is_file():
            raise WorkspaceError(f"Missing/nonregular source file: {path}")
        size, digest = path.stat().st_size, _hash(path)
        if expected is not None:
            if type(expected.get("size")) is not int or expected["size"] != size:
                raise WorkspaceError(f"Inventory size mismatch: {relative}")
            if expected.get("sha256") is not None and expected["sha256"] != digest:
                raise WorkspaceError(f"Inventory SHA-256 mismatch: {relative}")
        records.append({"path": relative, "source_path": relative, "category": category,
                        "size": size, "sha256": digest})

    if inventory is not None:
        if directories is not None:
            raise WorkspaceError("Use inventory or split directories, not both")
        if not isinstance(inventory, Mapping) or inventory.get("schema_version") != 1 or not isinstance(inventory.get("files"), list):
            raise WorkspaceError("Expected env_snapshot v1 inventory")
        root = _root(source_root if source_root is not None else inventory.get("root", ""), must_exist=True)
        sources = {category: str(root) for category in selected}
        boundaries = [str(root)]
        warnings = list(inventory.get("warnings") or [])
        for item in inventory["files"]:
            if not isinstance(item, Mapping) or item.get("category") not in CATEGORIES:
                raise WorkspaceError("Invalid inventory file category")
            add(item["category"], root, item.get("path"), item)
    else:
        if directories is not None and source_root is not None:
            raise WorkspaceError("Use source_root or directories, not both")
        if directories is None:
            if source_root is None:
                raise WorkspaceError("A split source root or inventory is required")
            root = _root(source_root, must_exist=True)
            boundaries = [str(root)]
            directories = {c: root / c for c in CATEGORIES if (root / c).exists() or (root / c).is_symlink()}
        if not isinstance(directories, Mapping) or not directories or any(c not in CATEGORIES for c in directories):
            raise WorkspaceError("Split directories must have known category keys")
        for category in CATEGORIES:
            if category not in directories:
                continue
            root = _root(directories[category], must_exist=True)
            sources[category] = str(root)
            for relative in _scan(root):
                add(category, root, relative)

    if not boundaries:
        boundaries = sorted(set(sources.values()))
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "kind": "vision-workspace",
        "categories": selected, "sources": sources, "source_roots": boundaries,
        "environment": environment,
        "files": sorted(records, key=lambda item: (item["path"].casefold(), item["path"])),
        "excluded": sorted(excluded, key=lambda item: (item["category"], item["path"])),
        "warnings": warnings,
    }
    if link_mode is not None:
        # Omitted when unspecified so manifests built by older callers keep
        # their exact identity and remain interchangeable with new ones.
        manifest["link_mode"] = _link_mode(link_mode)
    manifest["delivery_id"] = _delivery_id(manifest)
    manifest["manifest_id"] = _manifest_id(manifest)
    return _validate_manifest(manifest)


def _load(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspaceError(f"Cannot read workspace metadata: {path}") from exc
    if not isinstance(value, dict):
        raise WorkspaceError(f"Workspace metadata is not an object: {path}")
    return value


def _metadata(target: Path, manifest: dict[str, Any]) -> Path:
    meta = _under(target, METADATA_DIR)
    if meta.exists() and not meta.is_dir():
        raise WorkspaceError("Workspace metadata path is not a directory")
    for name in ("manifest.json", "plan.json", "state.json"):
        path = _under(target, METADATA_DIR + "/" + name)
        if not path.exists():
            continue
        data = _load(path)
        if name == "manifest.json":
            if _validate_manifest(data) != manifest:
                raise WorkspaceError("Existing workspace belongs to a different manifest")
        elif data.get("schema_version") != SCHEMA_VERSION or data.get("manifest_id") != manifest["manifest_id"]:
            raise WorkspaceError(f"Conflicting workspace metadata: {name}")
        elif name == "state.json" and (not isinstance(data.get("history"), list) or data.get("target_dir") != str(target)):
            raise WorkspaceError("Invalid existing workspace state")
    return meta


def _error(path: str, code: str, exc: Any) -> dict[str, str]:
    return {"path": path, "code": code, "message": str(exc)}


def plan_workspace(
    manifest: Mapping[str, Any], target_dir: str | Path, *, link_mode: str | None = None,
) -> dict[str, Any]:
    """Read-only full preflight. Any conflict blocks the entire apply.

    ``link_mode`` overrides the manifest hint and selects the planned action for
    each file. Project/evidence files are always planned as ``copy``; safe
    dependency categories are planned as ``hardlink`` only when the source and
    destination appear to share a volume. A link attempt that still fails at
    apply time is recorded and repaired with a copy.
    """
    value = _validate_manifest(manifest)
    mode = _link_mode(link_mode if link_mode is not None else value.get("link_mode"))
    target = _root(target_dir)
    sources = {c: _root(root, must_exist=True) for c, root in value["sources"].items()}
    boundaries = [_root(root, must_exist=True) for root in value["source_roots"]]
    if any(_overlap(source, target) for source in boundaries):
        raise WorkspaceError("Source and target must not overlap or contain one another")
    _metadata(target, value)
    files: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for item in value["files"]:
        try:
            source = _under(sources[item["category"]], item["source_path"])
            if not source.is_file() or source.stat().st_size != item["size"] or _hash(source) != item["sha256"]:
                raise WorkspaceError("Source missing or changed since manifest generation")
            dest = _under(target, item["path"])
            action = _planned_action(item, mode, source, dest)
            if dest.exists():
                if not _matches(dest, item):
                    raise WorkspaceError("Target exists with different content/type; refusing overwrite")
                action = "already_present"
            files.append({**item, "action": action})
        except (OSError, WorkspaceError) as exc:
            errors.append(_error(item["path"], "preflight_failed", exc))
    preflight = _environment_preflight(value)
    integrity_ok = not errors
    planned = {item["path"]: item["action"] for item in files}
    return {"schema_version": SCHEMA_VERSION, "manifest_id": value["manifest_id"],
            "delivery_id": value.get("delivery_id"), "environment": value.get("environment", {}),
            "integrity_ok": integrity_ok, "preflight": preflight, "link_mode": mode,
            "manifest": value, "target_dir": str(target), "dry_run": True,
            "status": "planned" if integrity_ok and preflight.get("ok") is not False else "blocked", "ok": integrity_ok and preflight.get("ok") is not False,
            "files": files, "errors": errors,
            "totals": {"file_count": len(value["files"]), "total_size": sum(i["size"] for i in value["files"]),
                       "copy_count": sum(a == "copy" for a in planned.values()),
                       "hardlink_count": sum(a == "hardlink" for a in planned.values()),
                       "already_present_count": sum(a == "already_present" for a in planned.values()),
                       "copy_size": sum(i["size"] for i in files if planned[i["path"]] == "copy"),
                       "hardlink_size": sum(i["size"] for i in files if planned[i["path"]] == "hardlink")}}


def _exclusive_json(path: Path, value: Any) -> None:
    _checked(path)
    payload = _json_bytes(value)
    try:
        with path.open("xb") as handle:
            handle.write(payload)
    except FileExistsError:
        if path.read_bytes() != payload:
            raise WorkspaceError(f"Refusing to overwrite metadata: {path}")


def _state(target: Path, manifest: dict[str, Any], status: str, errors: list[dict[str, str]]) -> dict[str, Any]:
    meta = _metadata(target, manifest)
    path = _under(target, METADATA_DIR + "/state.json")
    previous = _load(path) if path.exists() else {}
    entry = {"status": status, "at": datetime.now(timezone.utc).isoformat(), "errors": errors}
    state = {"schema_version": SCHEMA_VERSION, "manifest_id": manifest["manifest_id"],
             "target_dir": str(target), "status": status,
             "history": previous.get("history", []) + [entry]}
    fd, temporary = tempfile.mkstemp(prefix="state-", suffix=".tmp", dir=meta)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(_json_bytes(state))
        _checked(path)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return state


def create_workspace(
    manifest: Mapping[str, Any], target_dir: str | Path, *, apply: bool = False,
    link_mode: str | None = None,
) -> dict[str, Any]:
    """Preview by default; explicit apply materializes then verifies SHA-256.

    ``link_mode="hardlink"`` hardlinks only safe dependency categories
    (dependencies/machine_config/unknown) on the same volume. Project XML and
    companion files are always independent copies. Any per-file link failure
    (cross-volume, permissions, unsupported filesystem, post-link mismatch) is
    repaired by copying that file and recorded in ``fallbacks``/``actions``.

    The complete preflight runs again at apply time; no cached plan is trusted.
    Identical files are retained, different files are never overwritten. Failed
    apply may leave verified files and a failed state; retry is idempotent.
    """
    if type(apply) is not bool:
        raise WorkspaceError("apply must be an explicit boolean")
    plan = plan_workspace(manifest, target_dir, link_mode=link_mode)
    result = {**plan, "dry_run": not apply, "copied": [], "hardlinked": [],
              "already_present": [], "actions": {}, "fallbacks": [], "state": None}
    if not apply or not plan["ok"]:
        return result
    value, target = plan["manifest"], Path(plan["target_dir"])
    sizes = {item["path"]: item["size"] for item in value["files"]}
    meta = _metadata(target, value)
    meta.mkdir(parents=True, exist_ok=True)
    _exclusive_json(meta / "manifest.json", value)
    # Preserve the original execution plan on retries (actions can change).
    if not (meta / "plan.json").exists():
        _exclusive_json(meta / "plan.json", plan)
    result["state"] = _state(target, value, "materializing", [])
    for item in plan["files"]:
        created = False
        destination: Path | None = None
        try:
            source = _under(_root(value["sources"][item["category"]], must_exist=True), item["source_path"])
            destination = _under(target, item["path"])
            if source.stat().st_size != item["size"] or _hash(source) != item["sha256"]:
                raise WorkspaceError("Source changed during materialization")
            if destination.exists():
                if not _matches(destination, item):
                    raise WorkspaceError("Target changed during materialization")
                result["already_present"].append(item["path"])
                result["actions"][item["path"]] = "already_present"
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            _under(target, item["path"])
            if item["action"] == "hardlink":
                try:
                    os.link(source, destination)
                    created = True
                    if (destination.stat().st_size != item["size"]
                            or _hash(destination) != item["sha256"]
                            or not _same_file(source, destination)):
                        raise WorkspaceError("Post-hardlink SHA-256/size verification failed")
                except FileExistsError:
                    # Lost a race with another writer: keep it only if identical.
                    if not _matches(destination, item):
                        raise WorkspaceError("Target appeared with different content/type")
                    result["already_present"].append(item["path"])
                    result["actions"][item["path"]] = "already_present"
                    continue
                except (OSError, NotImplementedError, WorkspaceError) as exc:
                    if created:
                        try:
                            destination.unlink()
                        except FileNotFoundError:
                            pass
                        except OSError as cleanup_exc:
                            # A link we cannot remove must not be silently
                            # copied over; fail this file and keep evidence.
                            result["errors"].append(_error(item["path"], "cleanup_failed", cleanup_exc))
                            raise
                        created = False
                    result["fallbacks"].append({
                        "path": item["path"], "from": "hardlink", "to": "copy",
                        "reason": f"{type(exc).__name__}: {exc}",
                    })
                else:
                    result["hardlinked"].append(item["path"])
                    result["actions"][item["path"]] = "hardlink"
                    continue
            with source.open("rb") as src, destination.open("xb") as dst:
                created = True
                shutil.copyfileobj(src, dst, _CHUNK)
            if not _matches(destination, item):
                raise WorkspaceError("Post-copy SHA-256/size verification failed")
            result["copied"].append(item["path"])
            result["actions"][item["path"]] = "copy"
        except (OSError, WorkspaceError) as exc:
            result["errors"].append(_error(item["path"], "materialize_failed", exc))
            if created and destination is not None:
                # Only remove a file this attempt created, never a preexisting one.
                try:
                    _under(target, item["path"]).unlink()
                except FileNotFoundError:
                    pass
                except (OSError, WorkspaceError) as cleanup_exc:
                    result["errors"].append(_error(item["path"], "cleanup_failed", cleanup_exc))
            break
    result["totals"] = {
        **plan["totals"],
        "copy_count": len(result["copied"]),
        "hardlink_count": len(result["hardlinked"]),
        "already_present_count": len(result["already_present"]),
        "copy_size": sum(sizes[path] for path in result["copied"]),
        "hardlink_size": sum(sizes[path] for path in result["hardlinked"]),
    }
    if not result["errors"]:
        result["verification"] = verify_workspace(target, manifest=value)
        result["errors"].extend(result["verification"]["errors"])
    result["ok"] = not result["errors"]
    result["status"] = "ready" if result["ok"] else "failed"
    result["state"] = _state(target, value, result["status"], result["errors"])
    return result


def verify_workspace(
    target_dir: str | Path, *, manifest: Mapping[str, Any] | None = None, apply: bool = False,
) -> dict[str, Any]:
    """Verify manifest-listed files, without needing the sources or a host.

    Read-only by default. ``apply=True`` additionally records the verification
    result in an existing workspace state; it never repairs or activates files.
    Extra/unlisted target files are outside the verification scope.
    """
    if type(apply) is not bool:
        raise WorkspaceError("apply must be an explicit boolean")
    target = _root(target_dir)
    value = _validate_manifest(_load(_under(target, METADATA_DIR + "/manifest.json")) if manifest is None else manifest)
    _metadata(target, value)
    if apply:
        if any(_overlap(target, _root(source)) for source in value["source_roots"]):
            raise WorkspaceError("Cannot record verification in a source tree")
        if not _under(target, METADATA_DIR + "/manifest.json").is_file() or not _under(target, METADATA_DIR + "/state.json").is_file():
            raise WorkspaceError("Recording verification requires an existing workspace")
    errors: list[dict[str, str]] = []
    verified: list[str] = []
    for item in value["files"]:
        try:
            path = _under(target, item["path"])
            if not path.is_file():
                errors.append(_error(item["path"], "missing_file", "Expected a regular file"))
            elif path.stat().st_size != item["size"] or _hash(path) != item["sha256"]:
                errors.append(_error(item["path"], "hash_mismatch", "SHA-256/size differs from manifest"))
            else:
                verified.append(item["path"])
        except (OSError, WorkspaceError) as exc:
            errors.append(_error(item["path"], "unsafe_or_unreadable", exc))
    result: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "manifest_id": value["manifest_id"],
                              "delivery_id": value.get("delivery_id"), "environment": value.get("environment", {}),
                              "integrity_ok": not errors, "preflight": _environment_preflight(value),
                              "target_dir": str(target), "ok": not errors, "dry_run": not apply,
                              "status": "verified" if not errors else "verification_failed",
                              "verified": verified, "errors": errors}
    if result["preflight"].get("ok") is False:
        result["ok"] = False
        result["status"] = "verification_failed"
    if apply:
        result["state"] = _state(target, value, result["status"], errors)
    return result


__all__ = ["SCHEMA_VERSION", "CATEGORIES", "DEFAULT_CATEGORIES", "METADATA_DIR", "LINK_MODES",
           "HARDLINK_CATEGORIES", "WorkspaceError", "build_workspace_manifest", "plan_workspace",
           "create_workspace", "verify_workspace"]
