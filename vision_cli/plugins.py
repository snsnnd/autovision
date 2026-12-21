"""Drop-in external tool plugins shared by ``vision_cli`` and AutoVision Edge.

A plugin is a directory containing ``plugin.json`` and an entry file.  It is
discovered at runtime from (in precedence order):

* ``VCLI_PLUGIN_DIRS`` (``os.pathsep`` separated directories)
* ``<state_dir>/plugins``
* ``<state_dir>/../plugins`` (repo ``plugins/`` or Edge install ``plugins/``)
* ``%LOCALAPPDATA%\\AutoVisionEdge\\plugins`` on Windows

Plugins are trusted local code: they run with the caller's privileges and are
not sandboxed.  Actions that may change system/device state must declare
``"mutating": true``; ``--apply`` (CLI) / ``apply: true`` (Edge API) is then
required before the handler is called.  Actions that need Administrator rights
declare ``"admin": true`` and fail with ``ElevationRequiredError`` when invoked
without elevation.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .config import RuntimeConfig
from .elevate import ElevationRequiredError, is_admin
from .envelope import CommandResult
from .errors import RuntimeFailure, UsageError
from .write_semantics import RECEIPT_TIERS, WRITE_STATES, UNCHANGED, UNKNOWN

SCHEMA_VERSION = 1
PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ACTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PARAM_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})
_DANGER_LEVELS = ("low", "medium", "high")
_RESULT_KINDS = ("json", "text", "log", "table", "image")
_PLACEMENTS = ("tools", "dashboard")
_PROTOCOL_KEYS = frozenset({
    "ok", "data", "text", "error", "returncode", "phase",
    "write_state", "effect_tier", "partial",
})
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_TIMEOUT_SECONDS = 600.0
_DETACHED_PROCESSES: list[Any] = []


@dataclass(frozen=True)
class PluginAction:
    """One executable action declared by a plugin manifest."""

    id: str
    plugin_id: str
    action_id: str
    name: str
    description: str
    mutating: bool
    admin: bool
    danger: str
    confirm: str
    timeout_seconds: float
    params: dict[str, Any]
    presentation: dict[str, Any]
    handler: str | None
    runtime: dict[str, Any]
    plugin_dir: Path
    plugin_name: str
    plugin_version: str
    plugin_description: str
    usage: str
    category: str
    manifest_path: Path

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "plugin_id": self.plugin_id,
            "action_id": self.action_id,
            "name": self.name,
            "description": self.description,
            "mutating": self.mutating,
            "admin": self.admin,
            "danger": self.danger,
            "confirm": self.confirm,
            "timeout_seconds": self.timeout_seconds,
            "params": copy.deepcopy(self.params),
            "presentation": copy.deepcopy(self.presentation),
        }


@dataclass(frozen=True)
class PluginInfo:
    id: str
    name: str
    version: str
    description: str
    usage: str
    category: str
    root: str
    directory: str
    manifest: str
    runtime: dict[str, Any]
    presentation: dict[str, Any]
    package_sha256: str
    actions: tuple[PluginAction, ...]

    def to_public_dict(self) -> dict[str, Any]:
        runtime = {key: value for key, value in self.runtime.items() if key != "entry_path"}
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "usage": self.usage,
            "category": self.category,
            "root": self.root,
            "directory": self.directory,
            "manifest": self.manifest,
            "runtime": runtime,
            "presentation": copy.deepcopy(self.presentation),
            "package_sha256": self.package_sha256,
            "actions": [action.to_public_dict() for action in self.actions],
        }


@dataclass
class PluginContext:
    """Runtime context passed to Python plugin handlers."""

    plugin_id: str
    action_id: str
    plugin_dir: str
    state_dir: str
    project_dir: str
    bin_dir: str
    apply: bool
    is_admin: bool
    platform: str = sys.platform

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "action_id": self.action_id,
            "plugin_dir": self.plugin_dir,
            "state_dir": self.state_dir,
            "project_dir": self.project_dir,
            "bin_dir": self.bin_dir,
            "apply": self.apply,
            "is_admin": self.is_admin,
            "platform": self.platform,
        }


@dataclass
class _ScanResult:
    roots: list[dict[str, Any]] = field(default_factory=list)
    plugins: list[PluginInfo] = field(default_factory=list)
    actions: dict[str, PluginAction] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)


def _split_env_dirs(raw: str) -> list[Path]:
    parts: list[str] = []
    for chunk in (raw or "").splitlines():
        if not chunk.strip():
            continue
        # Accept os.pathsep; on Linux also accept ';' because Windows users
        # often copy a Windows-style list into env.
        separators = [os.pathsep]
        if os.pathsep != ";":
            separators.append(";")
        current = chunk
        for sep in separators:
            if sep in current:
                current = current.replace(sep, "\0")
        parts.extend(p for p in current.split("\0") if p.strip())
    return [Path(p.strip()).expanduser() for p in parts if p.strip()]


def plugin_roots(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    """Return ordered candidate plugin roots with their source labels."""
    roots: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(path: Path, source: str) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            resolved = path
        key = os.path.normcase(str(resolved))
        if key in seen:
            return
        seen.add(key)
        roots.append({
            "path": str(resolved),
            "source": source,
            "exists": resolved.is_dir(),
        })

    if os.environ.get("VCLI_PLUGIN_DISABLE_DEFAULTS", "").strip().lower() not in ("1", "true", "yes"):
        raw_env = os.environ.get("VCLI_PLUGIN_DIRS") or os.environ.get("VISION_PLUGIN_DIRS") or ""
        for path in _split_env_dirs(raw_env):
            add(path, "env")
        add(cfg.state_dir / "plugins", "state")
        add(cfg.state_dir.parent / "plugins", "shared")
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            add(Path(local_app_data) / "AutoVisionEdge" / "plugins", "edge")
        add(Path(__file__).resolve().parent.parent / "plugins", "repo")
    else:
        # Explicit override still works when defaults are disabled; useful in
        # isolated tests and portable deployments.
        raw_env = os.environ.get("VCLI_PLUGIN_DIRS") or os.environ.get("VISION_PLUGIN_DIRS") or ""
        for path in _split_env_dirs(raw_env):
            add(path, "env")
    return roots


def _iter_manifests(root: Path) -> list[Path]:
    manifests: list[Path] = []
    if (root / "plugin.json").is_file():
        manifests.append(root / "plugin.json")
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return manifests
    for child in children:
        if not child.is_dir() or child.name.startswith("."):
            continue
        manifest = child / "plugin.json"
        if manifest.is_file():
            manifests.append(manifest)
    return manifests


def _validate_params_schema(raw: Any, label: str) -> dict[str, Any]:
    if raw is None:
        return {"type": "object", "properties": {}}
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: params 必须是 JSON 对象")
    if raw.get("type", "object") != "object":
        raise ValueError(f"{label}: params.type 必须为 object")
    props_raw = raw.get("properties", {})
    if props_raw is None:
        props_raw = {}
    if not isinstance(props_raw, dict):
        raise ValueError(f"{label}: params.properties 必须是对象")
    props: dict[str, dict[str, Any]] = {}
    for name, spec in props_raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{label}: 参数名必须是非空字符串")
        if not isinstance(spec, dict):
            raise ValueError(f"{label}.{name}: 参数定义必须是对象")
        ptype = str(spec.get("type", "string"))
        if ptype not in _PARAM_TYPES:
            raise ValueError(f"{label}.{name}: 不支持的参数类型 {ptype!r}")
        item = copy.deepcopy(spec)
        item["type"] = ptype
        if "title" in item and not isinstance(item["title"], str):
            raise ValueError(f"{label}.{name}: title 必须是字符串")
        if "description" in item and not isinstance(item["description"], str):
            raise ValueError(f"{label}.{name}: description 必须是字符串")
        if "enum" in item:
            if not isinstance(item["enum"], list) or not item["enum"]:
                raise ValueError(f"{label}.{name}: enum 必须是非空数组")
        if "sensitive" in item and not isinstance(item["sensitive"], bool):
            raise ValueError(f"{label}.{name}: sensitive 必须是布尔值")
        if "default" in item:
            _check_param_type(name, item["default"], item, label)
        props[name] = item
    required = raw.get("required", [])
    if required is None:
        required = []
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise ValueError(f"{label}: params.required 必须是字符串数组")
    unknown_required = [name for name in required if name not in props]
    if unknown_required:
        raise ValueError(f"{label}: params.required 引用了未定义参数 {unknown_required}")
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = list(required)
    if "additionalProperties" in raw:
        if not isinstance(raw["additionalProperties"], bool):
            raise ValueError(f"{label}: additionalProperties 必须是布尔值")
        schema["additionalProperties"] = raw["additionalProperties"]
    return schema


def _check_param_type(name: str, value: Any, spec: Mapping[str, Any], label: str) -> None:
    ptype = spec.get("type", "string")
    if ptype == "string":
        ok = isinstance(value, str)
    elif ptype == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif ptype == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif ptype == "boolean":
        ok = isinstance(value, bool)
    elif ptype == "array":
        ok = isinstance(value, list)
    else:
        ok = isinstance(value, dict)
    if not ok:
        raise ValueError(f"{label}.{name}: 参数类型应为 {ptype}")
    if "enum" in spec and value not in spec["enum"]:
        raise ValueError(f"{label}.{name}: 参数值不在 enum 允许范围")


def _validate_runtime(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: runtime 必须是对象")
    rtype = str(raw.get("type") or "").strip().lower()
    if rtype not in ("python", "command"):
        raise ValueError(f"{label}: runtime.type 仅支持 python 或 command")
    if rtype == "python":
        entry = str(raw.get("entry") or "main.py").strip()
        if not entry:
            raise ValueError(f"{label}: runtime.entry 不能为空")
        return {"type": "python", "entry": entry}
    command = raw.get("command")
    if not isinstance(command, list) or not command or any(not isinstance(t, str) or not t for t in command):
        raise ValueError(f"{label}: runtime.command 必须是非空字符串数组")
    return {"type": "command", "command": list(command)}


def _validate_plugin_presentation(raw: Any, label: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: presentation 必须是对象")
    out: dict[str, Any] = {}
    if "icon" in raw:
        if not isinstance(raw["icon"], str) or len(raw["icon"]) > 64:
            raise ValueError(f"{label}: presentation.icon 必须是 <=64 字符的字符串")
        out["icon"] = raw["icon"].strip()
    if "order" in raw:
        value = raw["order"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{label}: presentation.order 必须是数字")
        out["order"] = value
    if "tags" in raw:
        tags = raw["tags"]
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise ValueError(f"{label}: presentation.tags 必须是字符串数组")
        if len(tags) > 20:
            raise ValueError(f"{label}: presentation.tags 最多 20 项")
        out["tags"] = [tag.strip()[:40] for tag in tags if tag.strip()]
    for key, value in raw.items():
        if key not in out and key not in ("icon", "order", "tags") and isinstance(value, (str, int, float, bool)):
            out[key] = value
    return out


def _validate_action_presentation(raw: Any, label: str) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: presentation 必须是对象")
    placement_raw = raw.get("placement", ["tools"])
    if isinstance(placement_raw, str):
        placement_raw = [placement_raw]
    if not isinstance(placement_raw, list) or not placement_raw:
        raise ValueError(f"{label}: presentation.placement 必须是非空数组")
    placement: list[str] = []
    for item in placement_raw:
        if item not in _PLACEMENTS:
            raise ValueError(f"{label}: presentation.placement 仅支持 tools/dashboard")
        if item not in placement:
            placement.append(item)
    result_kind = str(raw.get("result_kind") or "json").strip().lower()
    if result_kind not in _RESULT_KINDS:
        raise ValueError(f"{label}: presentation.result_kind 仅支持 {'/'.join(_RESULT_KINDS)}")
    order_raw = raw.get("order", 0)
    if isinstance(order_raw, bool) or not isinstance(order_raw, (int, float)) or not math.isfinite(float(order_raw)):
        raise ValueError(f"{label}: presentation.order 必须是数字")
    button_label = raw.get("button_label", "")
    if not isinstance(button_label, str) or len(button_label) > 64:
        raise ValueError(f"{label}: presentation.button_label 必须是 <=64 字符的字符串")
    hidden = raw.get("hidden", False)
    if not isinstance(hidden, bool):
        raise ValueError(f"{label}: presentation.hidden 必须是布尔值")
    window = str(raw.get("window") or "inline").strip().lower()
    if window not in ("inline", "detached", "external"):
        raise ValueError(f"{label}: presentation.window 仅支持 inline/detached/external")
    out: dict[str, Any] = {
        "placement": placement,
        "result_kind": result_kind,
        "order": order_raw,
        "button_label": button_label.strip(),
        "hidden": hidden,
        "window": window,
    }
    for dim in ("width", "height"):
        if dim in raw:
            value = raw[dim]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (300 <= float(value) <= 3000):
                raise ValueError(f"{label}: presentation.{dim} 必须在 300..3000 之间")
            out[dim] = int(value)
    for key, value in raw.items():
        if key not in out and key not in ("placement", "result_kind", "order", "button_label", "hidden", "window", "width", "height") and isinstance(value, (str, int, float, bool)):
            out[key] = value
    return out


def _plugin_tree_sha256(plugin_dir: Path) -> str:
    """Deterministic digest of a plugin directory, excluding caches/install metadata."""
    digest = hashlib.sha256()
    try:
        files = sorted(path for path in plugin_dir.rglob("*") if path.is_file())
    except OSError:
        return ""
    for path in files:
        try:
            rel = path.relative_to(plugin_dir).as_posix()
        except ValueError:
            continue
        parts = rel.split("/")
        if any(part in ("__pycache__", ".git") for part in parts) or rel.endswith((".pyc", ".pyo", ".installed.json")):
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
        digest.update(b"\0")
    return digest.hexdigest()


def _load_plugin_manifest(manifest_path: Path, root: Path) -> PluginInfo:
    label = str(manifest_path)
    try:
        if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("plugin.json 超过 1 MiB 上限")
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"{label}: JSON 解析失败: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"{label}: 无法读取: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: 顶层必须是 JSON 对象")
    schema_version = raw.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ValueError(f"{label}: schema_version 必须为 {SCHEMA_VERSION}")
    plugin_id = str(raw.get("id") or "").strip()
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ValueError(f"{label}: id 必须匹配 {PLUGIN_ID_RE.pattern}")
    version = str(raw.get("version") or "0.0.0").strip() or "0.0.0"
    if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$", version):
        raise ValueError(f"{label}: version 格式不合法")
    name = str(raw.get("name") or plugin_id).strip() or plugin_id
    description = str(raw.get("description") or "").strip()
    usage_raw = raw.get("usage", "")
    if not isinstance(usage_raw, str):
        raise ValueError(f"{label}: usage 必须是字符串")
    if len(usage_raw) > 32768:
        raise ValueError(f"{label}: usage 不能超过 32768 字符")
    usage = usage_raw.strip()
    category = str(raw.get("category") or "通用").strip() or "通用"
    runtime = _validate_runtime(raw.get("runtime"), label)
    presentation = _validate_plugin_presentation(raw.get("presentation"), label)
    plugin_dir = manifest_path.parent.resolve()
    _resolve_runtime_paths(plugin_dir, runtime, label)
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list) or not actions_raw:
        raise ValueError(f"{label}: actions 必须是非空数组")
    actions: list[PluginAction] = []
    for index, raw_action in enumerate(actions_raw):
        alabel = f"{label}.actions[{index}]"
        if not isinstance(raw_action, dict):
            raise ValueError(f"{alabel}: 动作必须是对象")
        action_id = str(raw_action.get("id") or "").strip()
        if not ACTION_ID_RE.match(action_id):
            raise ValueError(f"{alabel}: id 必须匹配 {ACTION_ID_RE.pattern}")
        full_id = f"{plugin_id}.{action_id}"
        mutating = raw_action.get("mutating", False)
        admin = raw_action.get("admin", False)
        if not isinstance(mutating, bool):
            raise ValueError(f"{alabel}: mutating 必须是布尔值")
        if not isinstance(admin, bool):
            raise ValueError(f"{alabel}: admin 必须是布尔值")
        danger_raw = raw_action.get("danger")
        if danger_raw is None:
            danger = "high" if mutating else "low"
        elif danger_raw in _DANGER_LEVELS:
            danger = str(danger_raw)
        else:
            raise ValueError(f"{alabel}: danger 仅支持 low/medium/high")
        confirm = raw_action.get("confirm", "")
        if not isinstance(confirm, str):
            raise ValueError(f"{alabel}: confirm 必须是字符串")
        timeout_raw = raw_action.get("timeout_seconds", 30)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
            raise ValueError(f"{alabel}: timeout_seconds 必须是数字")
        timeout_seconds = float(timeout_raw)
        if not (0.1 <= timeout_seconds <= _MAX_TIMEOUT_SECONDS):
            raise ValueError(f"{alabel}: timeout_seconds 必须在 0.1..{_MAX_TIMEOUT_SECONDS} 之间")
        params = _validate_params_schema(raw_action.get("params"), alabel)
        action_presentation = _validate_action_presentation(raw_action.get("presentation"), alabel)
        if action_presentation.get("window") == "external" and runtime["type"] != "command":
            raise ValueError(f"{alabel}: presentation.window=external 仅支持 runtime.type=command")
        handler: str | None = None
        action_runtime = copy.deepcopy(runtime)
        if runtime["type"] == "python":
            handler = str(raw_action.get("handler") or "").strip()
            if not handler or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", handler):
                raise ValueError(f"{alabel}: python 动作必须提供合法 handler 函数名")
        else:
            if "command" in raw_action:
                command = raw_action["command"]
                if not isinstance(command, list) or not command or any(not isinstance(t, str) or not t for t in command):
                    raise ValueError(f"{alabel}: command 必须是非空字符串数组")
                action_runtime = {"type": "command", "command": list(command)}
                _resolve_runtime_paths(plugin_dir, action_runtime, alabel)
        actions.append(PluginAction(
            id=full_id,
            plugin_id=plugin_id,
            action_id=action_id,
            name=str(raw_action.get("name") or action_id).strip() or action_id,
            description=str(raw_action.get("description") or "").strip(),
            mutating=mutating,
            admin=admin,
            danger=danger,
            confirm=confirm,
            timeout_seconds=timeout_seconds,
            params=params,
            presentation=action_presentation,
            handler=handler,
            runtime=action_runtime,
            plugin_dir=plugin_dir,
            plugin_name=name,
            plugin_version=version,
            plugin_description=description,
            usage=usage,
            category=category,
            manifest_path=manifest_path,
        ))
    seen_action_ids: set[str] = set()
    for action in actions:
        if action.id in seen_action_ids:
            raise ValueError(f"{label}: 动作 id 重复: {action.id}")
        seen_action_ids.add(action.id)
    return PluginInfo(
        id=plugin_id,
        name=name,
        version=version,
        description=description,
        usage=usage,
        category=category,
        root=str(root),
        directory=str(plugin_dir),
        manifest=str(manifest_path),
        runtime=runtime,
        presentation=presentation,
        package_sha256=_plugin_tree_sha256(plugin_dir),
        actions=tuple(actions),
    )


def _resolve_runtime_paths(plugin_dir: Path, runtime: dict[str, Any], label: str) -> None:
    if runtime.get("type") == "python":
        entry = (plugin_dir / str(runtime["entry"])).resolve()
        try:
            entry.relative_to(plugin_dir)
        except ValueError as exc:
            raise ValueError(f"{label}: runtime.entry 必须位于插件目录内") from exc
        if not entry.is_file():
            raise ValueError(f"{label}: 找不到入口文件 {runtime['entry']}")
        runtime["entry_path"] = str(entry)


def _scan(cfg: RuntimeConfig) -> _ScanResult:
    result = _ScanResult(roots=plugin_roots(cfg))
    seen_plugins: set[str] = set()
    seen_plugin_manifests: dict[str, str] = {}
    seen_actions: dict[str, str] = {}
    for root_info in result.roots:
        root = Path(root_info["path"])
        if not root_info["exists"]:
            continue
        for manifest_path in _iter_manifests(root):
            try:
                plugin = _load_plugin_manifest(manifest_path, root)
            except Exception as exc:  # noqa: BLE001 - one bad plugin must not hide others
                result.errors.append({"path": str(manifest_path), "error": str(exc)})
                continue
            if plugin.id in seen_plugins:
                result.errors.append({
                    "path": plugin.manifest,
                    "error": f"插件 id 重复，已忽略: {plugin.id}（先前来自 {seen_plugin_manifests.get(plugin.id, 'earlier root')}）",
                })
                continue
            conflict = next((action.id for action in plugin.actions if action.id in seen_actions), None)
            if conflict is not None:
                result.errors.append({
                    "path": plugin.manifest,
                    "error": f"动作 id 重复，已忽略: {conflict}（先前来自 {seen_actions[conflict]}）",
                })
                continue
            seen_plugins.add(plugin.id)
            seen_plugin_manifests[plugin.id] = str(plugin.manifest)
            result.plugins.append(plugin)
            for action in plugin.actions:
                result.actions[action.id] = action
                seen_actions[action.id] = str(action.manifest_path)
    result.plugins.sort(key=lambda p: (p.category.lower(), p.id))
    return result


def resolve_action(cfg: RuntimeConfig, action_id: str) -> PluginAction:
    """Return one action by full id, or raise ``UsageError``."""
    action = _scan(cfg).actions.get(str(action_id or "").strip())
    if action is None:
        raise UsageError(f"未找到插件动作: {action_id}")
    return action


def list_plugins(cfg: RuntimeConfig) -> dict[str, Any]:
    """Discover plugins and return JSON-ready metadata without executing code."""
    scan = _scan(cfg)
    counts: dict[str, int] = {}
    for plugin in scan.plugins:
        counts[plugin.root] = counts.get(plugin.root, 0) + 1
    roots = [{**root, "plugin_count": counts.get(root["path"], 0)} for root in scan.roots]
    return {
        "schema_version": SCHEMA_VERSION,
        "roots": roots,
        "plugins": [plugin.to_public_dict() for plugin in scan.plugins],
        "errors": list(scan.errors),
    }


def default_install_dir(cfg: RuntimeConfig) -> Path:
    """Shared plugin directory used by Edge installs (or repo plugins/ in source mode)."""
    return (cfg.state_dir.parent / "plugins").resolve()


def read_plugin_directory(plugin_dir: str | Path) -> PluginInfo:
    directory = Path(plugin_dir).expanduser().resolve()
    if directory.is_file() and directory.name == "plugin.json":
        directory = directory.parent
    manifest = directory / "plugin.json"
    if not manifest.is_file():
        raise UsageError(f"插件目录缺少 plugin.json: {directory}")
    try:
        return _load_plugin_manifest(manifest, directory.parent)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc


def plugin_inventory(cfg: RuntimeConfig) -> dict[str, Any]:
    """Compact plugin inventory for Runner/Edge reports (not telemetry)."""
    scan = _scan(cfg)
    rows = []
    for plugin in scan.plugins:
        rows.append({
            "id": plugin.id,
            "name": plugin.name,
            "version": plugin.version,
            "category": plugin.category,
            "sha256": plugin.package_sha256,
            "root": plugin.root,
            "actions": [action.id for action in plugin.actions],
            "mutating": any(action.mutating for action in plugin.actions),
            "admin": any(action.admin for action in plugin.actions),
        })
    return {
        "plugins": rows,
        "errors": [
            {"path": str(item.get("path") or ""), "error": str(item.get("error") or "")[:300]}
            for item in scan.errors
        ],
    }


def _runs_path(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "plugin_runs" / "runs.jsonl"


def _redact_preview(value: Any, key: str = "", depth: int = 0) -> Any:
    lowered = key.lower()
    if any(token in lowered for token in ("password", "passwd", "secret", "token", "api_key", "apikey")):
        return "***"
    if depth > 3:
        return str(value)[:120]
    if isinstance(value, str):
        return value[:200]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, list):
        return [_redact_preview(item, "", depth + 1) for item in value[:20]]
    if isinstance(value, Mapping):
        return {
            str(k): _redact_preview(v, str(k), depth + 1)
            for k, v in list(value.items())[:20]
        }
    return str(value)[:120]


def _sanitize_run_params(action: PluginAction, params: Mapping[str, Any]) -> dict[str, Any]:
    props = action.params.get("properties", {})
    out: dict[str, Any] = {}
    for key, value in params.items():
        spec = props.get(key) or {}
        if isinstance(spec, Mapping) and spec.get("sensitive") is True:
            out[key] = "***"
        else:
            out[key] = _redact_preview(value, key)
    return out


def _record_plugin_run(
    cfg: RuntimeConfig,
    action: PluginAction,
    params: Mapping[str, Any],
    *,
    run_id: str,
    apply: bool,
    ok: bool,
    returncode: int,
    phase: str,
    error: str | None,
    text: str,
    write_state: str,
    applied: bool,
    duration_ms: float,
) -> None:
    now = datetime.now().astimezone()
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "ts": now.isoformat(timespec="seconds"),
        "ts_epoch": round(now.timestamp(), 3),
        "action": action.id,
        "plugin_id": action.plugin_id,
        "name": action.name,
        "category": action.category,
        "mutating": action.mutating,
        "admin": action.admin,
        "apply": bool(apply and action.mutating),
        "ok": bool(ok),
        "returncode": int(returncode),
        "phase": phase,
        "error": (str(error)[:500] if error else None),
        "text": (text or "")[:1000],
        "write_state": write_state if write_state in WRITE_STATES else UNKNOWN,
        "applied": bool(applied),
        "duration_ms": round(float(duration_ms), 2),
        "params": _sanitize_run_params(action, params),
    }
    path = _runs_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size >= 1024 * 1024:
            archive = path.with_name("runs.1.jsonl")
            try:
                path.replace(archive)
            except OSError:
                pass
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def list_plugin_runs(
    cfg: RuntimeConfig,
    *,
    limit: int = 50,
    action_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return recent plugin executions (newest first), bounded and corrupt-line tolerant."""
    limit = max(1, min(200, int(limit or 50)))
    directory = cfg.state_dir / "plugin_runs"
    files = [directory / "runs.1.jsonl", directory / "runs.jsonl"]
    records: list[dict[str, Any]] = []
    for path in files:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            if action_id and item.get("action") != action_id:
                continue
            records.append(item)
    records.reverse()
    return records[:limit]


def _resolve_public_action(cfg: RuntimeConfig, target: str) -> tuple[PluginInfo | None, PluginAction | None]:
    needle = str(target or "").strip()
    if not needle:
        raise UsageError("请提供插件 id 或动作 id（如 firewall.status）")
    scan = _scan(cfg)
    for plugin in scan.plugins:
        if plugin.id == needle:
            return plugin, None
        for action in plugin.actions:
            if action.id == needle:
                return plugin, action
    raise UsageError(f"未找到插件或动作: {needle}")


def show_plugin(cfg: RuntimeConfig, target: str) -> dict[str, Any]:
    plugin, action = _resolve_public_action(cfg, target)
    if action is not None:
        return {
            "plugin": plugin.to_public_dict() if plugin else None,
            "action": action.to_public_dict(),
        }
    return {"plugin": plugin.to_public_dict() if plugin else None, "action": None}


def _python_handler_exists(action: PluginAction) -> tuple[bool, str]:
    entry = Path(str(action.runtime.get("entry_path") or ""))
    if not entry.is_file():
        return False, f"入口文件不存在: {entry}"
    if not action.handler:
        return False, "缺少 handler"
    try:
        source = entry.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=str(entry))
    except (OSError, SyntaxError, ValueError) as exc:
        return False, f"入口文件无法解析: {exc}"
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == action.handler:
            return True, ""
    return False, f"入口文件缺少函数 {action.handler}"


def validate_plugins(cfg: RuntimeConfig) -> dict[str, Any]:
    """Validate manifests and lightweight handler declarations without running them."""
    scan = _scan(cfg)
    warnings: list[dict[str, Any]] = []
    for plugin in scan.plugins:
        for action in plugin.actions:
            if action.runtime.get("type") == "python":
                ok, problem = _python_handler_exists(action)
                if not ok:
                    warnings.append({"path": str(action.manifest_path), "action": action.id, "error": problem})
            else:
                command = action.runtime.get("command") or []
                first = next((tok for tok in command if not tok.startswith("{")), "")
                if first and ("/" in first or "\\" in first):
                    candidate = (action.plugin_dir / first).resolve()
                    if not candidate.is_file():
                        warnings.append({
                            "path": str(action.manifest_path),
                            "action": action.id,
                            "error": f"找不到可执行/脚本文件: {first}",
                        })
    errors = list(scan.errors) + warnings
    return {
        "schema_version": SCHEMA_VERSION,
        "roots": scan.roots,
        "plugin_count": len(scan.plugins),
        "action_count": len(scan.actions),
        "plugins": [plugin.id for plugin in scan.plugins],
        "errors": errors,
        "valid": not errors,
    }


def _coerce_scalar(value: Any, spec: Mapping[str, Any], key: str) -> Any:
    ptype = spec.get("type", "string")
    if ptype == "string":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise UsageError(f"参数 {key} 应为字符串")
        coerced: Any = value
    elif ptype == "integer":
        if isinstance(value, bool):
            raise UsageError(f"参数 {key} 应为整数")
        if isinstance(value, int):
            coerced = value
        elif isinstance(value, str) and re.match(r"^[+-]?\d+$", value.strip()):
            coerced = int(value.strip())
        else:
            raise UsageError(f"参数 {key} 应为整数")
    elif ptype == "number":
        if isinstance(value, bool):
            raise UsageError(f"参数 {key} 应为数字")
        if isinstance(value, (int, float)):
            coerced = float(value)
        elif isinstance(value, str):
            try:
                coerced = float(value.strip())
            except ValueError as exc:
                raise UsageError(f"参数 {key} 应为数字") from exc
        else:
            raise UsageError(f"参数 {key} 应为数字")
        if not (coerced == coerced and abs(coerced) != float("inf")):
            raise UsageError(f"参数 {key} 必须是有限数字")
    elif ptype == "boolean":
        if isinstance(value, bool):
            coerced = value
        elif isinstance(value, str):
            low = value.strip().lower()
            if low in ("1", "true", "yes", "on"):
                coerced = True
            elif low in ("0", "false", "no", "off"):
                coerced = False
            else:
                raise UsageError(f"参数 {key} 应为布尔值 (true/false)")
        else:
            raise UsageError(f"参数 {key} 应为布尔值")
    elif ptype == "array":
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise UsageError(f"参数 {key} 不是合法 JSON 数组") from exc
        if not isinstance(value, list):
            raise UsageError(f"参数 {key} 应为数组")
        coerced = value
    else:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise UsageError(f"参数 {key} 不是合法 JSON 对象") from exc
        if not isinstance(value, dict):
            raise UsageError(f"参数 {key} 应为对象")
        coerced = value
    if "enum" in spec and coerced not in spec["enum"]:
        raise UsageError(f"参数 {key} 必须是 {spec['enum']} 之一")
    if ptype in ("integer", "number"):
        if "minimum" in spec and coerced < spec["minimum"]:
            raise UsageError(f"参数 {key} 不能小于 {spec['minimum']}")
        if "maximum" in spec and coerced > spec["maximum"]:
            raise UsageError(f"参数 {key} 不能大于 {spec['maximum']}")
    return coerced


def parse_cli_params(action: PluginAction, items: list[str] | None) -> dict[str, Any]:
    """Parse repeated ``--param key=value`` strings using the action schema."""
    props = action.params.get("properties", {})
    out: dict[str, Any] = {}
    for raw in items or []:
        if "=" not in str(raw):
            raise UsageError(f"--param 格式应为 key=value，收到: {raw}")
        key, value = str(raw).split("=", 1)
        key = key.strip()
        if not key:
            raise UsageError("--param 的 key 不能为空")
        spec = props.get(key)
        if spec is None:
            out[key] = value
        else:
            out[key] = _coerce_scalar(value, spec, key)
    return out


def normalize_params(action: PluginAction, raw_params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate/coerce action parameters against the manifest subset schema."""
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, Mapping):
        raise UsageError("插件动作 params 必须是 JSON 对象")
    schema = action.params
    props: dict[str, dict[str, Any]] = schema.get("properties", {})
    required = schema.get("required", [])
    out: dict[str, Any] = {}
    for key, spec in props.items():
        if key in raw_params and raw_params[key] is not None:
            out[key] = _coerce_scalar(raw_params[key], spec, key)
        elif "default" in spec:
            out[key] = copy.deepcopy(spec["default"])
    for key in required:
        if key not in out:
            raise UsageError(f"缺少必填参数: {key}")
    if schema.get("additionalProperties") is not True:
        unknown = sorted(set(raw_params) - set(props))
        if unknown:
            raise UsageError(f"未知参数: {', '.join(unknown)}")
    for key in sorted(set(raw_params) - set(props)):
        out[key] = raw_params[key]
    return out


def _resolve_command_tokens(action: PluginAction, cfg: RuntimeConfig) -> list[str]:
    command = list(action.runtime.get("command") or [])
    if not command:
        raise RuntimeFailure(f"插件动作未配置命令: {action.id}")
    replacements = {
        "{python}": sys.executable,
        "{plugin_dir}": str(action.plugin_dir),
        "{state_dir}": str(cfg.state_dir),
    }
    resolved: list[str] = []
    for token in command:
        text = token
        for marker, value in replacements.items():
            if marker in text:
                text = text.replace(marker, value)
        resolved.append(text)
    return resolved


def _build_context(cfg: RuntimeConfig, action: PluginAction, apply: bool) -> PluginContext:
    return PluginContext(
        plugin_id=action.plugin_id,
        action_id=action.id,
        plugin_dir=str(action.plugin_dir),
        state_dir=str(cfg.state_dir),
        project_dir=str(cfg.project_dir),
        bin_dir=str(cfg.bin_dir),
        apply=apply,
        is_admin=bool(is_admin()),
        platform=sys.platform,
    )


def _load_python_module(action: PluginAction) -> Any:
    entry = Path(str(action.runtime.get("entry_path") or ""))
    if not entry.is_file():
        raise RuntimeFailure(f"插件入口文件不存在: {entry}")
    module_name = f"vcli_plugin_{re.sub(r'[^A-Za-z0-9_]', '_', action.plugin_id)}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, entry)
    if spec is None or spec.loader is None:
        raise RuntimeFailure(f"无法加载插件入口: {entry}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_python_action(cfg: RuntimeConfig, action: PluginAction, params: dict[str, Any], timeout: float) -> Any:
    if not action.handler:
        raise RuntimeFailure(f"插件动作缺少 handler: {action.id}")
    ctx = _build_context(cfg, action, apply=True if action.mutating else False)
    results: "queue.Queue[tuple[str, Any]]" = queue.Queue(maxsize=1)

    def worker() -> None:
        plugin_dir = str(action.plugin_dir)
        added_path = plugin_dir not in sys.path
        if added_path:
            sys.path.insert(0, plugin_dir)
        try:
            module = _load_python_module(action)
            handler = getattr(module, action.handler or "", None)
            if not callable(handler):
                raise RuntimeFailure(f"插件入口缺少可调用函数: {action.handler}")
            results.put(("ok", handler(ctx, params)))
        except BaseException as exc:  # noqa: BLE001 - propagate structured failure
            results.put(("err", exc))
        finally:
            if added_path:
                try:
                    sys.path.remove(plugin_dir)
                except ValueError:
                    pass

    thread = threading.Thread(target=worker, name=f"vcli-plugin-{action.id}", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise RuntimeFailure(f"插件动作执行超时（{timeout:g}s）: {action.id}")
    try:
        status, value = results.get_nowait()
    except queue.Empty as exc:
        raise RuntimeFailure(f"插件动作未返回结果: {action.id}") from exc
    if status == "err":
        exc = value
        if isinstance(exc, ElevationRequiredError):
            raise exc
        if isinstance(exc, UsageError):
            raise exc
        if isinstance(exc, RuntimeFailure):
            raise exc
        raise RuntimeFailure(f"插件动作执行失败: {type(exc).__name__}: {exc}")
    return value


def _launch_external_action(cfg: RuntimeConfig, action: PluginAction, params: dict[str, Any]) -> dict[str, Any]:
    """Launch an external plugin window/process without waiting for it to exit."""
    argv = _resolve_command_tokens(action, cfg)
    ctx = _build_context(cfg, action, apply=True if action.mutating else False)
    env = os.environ.copy()
    env["VCLI_PLUGIN_ID"] = action.plugin_id
    env["VCLI_PLUGIN_ACTION"] = action.id
    env["VCLI_PLUGIN_DIR"] = str(action.plugin_dir)
    env["VCLI_PLUGIN_PARAMS"] = json.dumps(params, ensure_ascii=False)
    env["VCLI_PLUGIN_APPLY"] = "1" if ctx.apply else "0"
    kwargs: dict[str, Any] = {
        "cwd": str(action.plugin_dir),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "shell": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        _DETACHED_PROCESSES[:] = [p for p in _DETACHED_PROCESSES if p.poll() is None][-48:]
        process = subprocess.Popen(argv, **kwargs)
        _DETACHED_PROCESSES.append(process)
    except OSError as exc:
        raise RuntimeFailure(f"无法启动插件独立窗口: {exc}") from exc
    return {
        "ok": True,
        "data": {
            "pid": process.pid,
            "detached": True,
            "action": action.id,
            "plugin": action.plugin_id,
        },
        "text": f"已启动独立窗口 (PID {process.pid}): {action.name}",
    }


def _run_command_action(cfg: RuntimeConfig, action: PluginAction, params: dict[str, Any], timeout: float) -> Any:
    argv = _resolve_command_tokens(action, cfg)
    ctx = _build_context(cfg, action, apply=True if action.mutating else False)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "plugin_id": action.plugin_id,
        "action_id": action.id,
        "action": action.action_id,
        "params": params,
        "apply": ctx.apply,
        "context": ctx.to_dict(),
    }
    env = os.environ.copy()
    env["VCLI_PLUGIN_ID"] = action.plugin_id
    env["VCLI_PLUGIN_ACTION"] = action.id
    env["VCLI_PLUGIN_DIR"] = str(action.plugin_dir)
    try:
        completed = subprocess.run(
            argv,
            cwd=str(action.plugin_dir),
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeFailure(f"插件动作执行超时（{timeout:g}s）: {action.id}") from exc
    except OSError as exc:
        raise RuntimeFailure(f"插件命令启动失败: {exc}") from exc
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        raise RuntimeFailure(
            f"插件命令退出码 {completed.returncode}: {action.id}"
            + (f"；stderr: {stderr[:500]}" if stderr else "")
        )
    stdout = (completed.stdout or "").strip()
    if not stdout:
        raise RuntimeFailure(f"插件命令未输出 JSON: {action.id}")
    try:
        return json.loads(stdout)
    except ValueError as exc:
        raise RuntimeFailure(f"插件命令输出不是合法 JSON: {stdout[:300]}") from exc


def _normalize_action_result(
    action: PluginAction,
    raw_result: Any,
    *,
    apply: bool,
) -> CommandResult:
    if isinstance(raw_result, CommandResult):
        raw_result = {
            "ok": raw_result.returncode == 0,
            "returncode": raw_result.returncode,
            "phase": raw_result.phase,
            "error": raw_result.error,
            "data": dict(raw_result.data),
            "text": raw_result.text,
        }
    if not isinstance(raw_result, dict):
        raw_result = {"data": raw_result}
    ok_flag = raw_result.get("ok", True) is not False
    error = raw_result.get("error")
    if error is not None and not isinstance(error, str):
        error = json.dumps(error, ensure_ascii=False, default=str)
    failed = (not ok_flag) or bool(error)
    rc_raw = raw_result.get("returncode")
    if isinstance(rc_raw, int) and not isinstance(rc_raw, bool) and rc_raw != 0:
        rc = rc_raw
    else:
        rc = 1 if failed else 0
    if failed and rc == 0:
        rc = 1
    if not failed:
        error = None
    phase = str(raw_result.get("phase") or ("ok" if rc == 0 else "runtime"))
    if "data" in raw_result:
        raw_data = raw_result.get("data")
        if isinstance(raw_data, dict):
            data = copy.deepcopy(raw_data)
        elif raw_data is None:
            data = {}
        else:
            data = {"value": copy.deepcopy(raw_data)}
    else:
        data = copy.deepcopy({k: v for k, v in raw_result.items() if k not in _PROTOCOL_KEYS})
    text_raw = raw_result.get("text")
    text = str(text_raw) if text_raw is not None else (
        f"plugin {action.id}: {'ok' if rc == 0 else 'failed'}"
    )
    partial = bool(raw_result.get("partial", False))

    explicit_state = raw_result.get("write_state")
    if explicit_state not in WRITE_STATES:
        explicit_state = None
    if explicit_state is None:
        if not action.mutating:
            explicit_state = UNCHANGED
        else:
            explicit_state = UNKNOWN
    data["plugin"] = {
        "id": action.plugin_id,
        "name": action.plugin_name,
        "version": action.plugin_version,
        "action": action.id,
        "action_name": action.name,
        "mutating": action.mutating,
        "admin": action.admin,
        "apply": bool(apply and action.mutating),
    }
    data["write_state"] = explicit_state
    data.setdefault("applied", bool(apply and action.mutating and rc == 0))
    explicit_tier = raw_result.get("effect_tier")
    if isinstance(explicit_tier, str) and explicit_tier in RECEIPT_TIERS:
        data["effect_tier"] = explicit_tier
    elif not action.mutating:
        data.setdefault("effect_tier", "read")
    return CommandResult(
        data=data,
        text=text,
        returncode=rc,
        phase=phase,
        error=error,
        partial=partial,
    )


def run_action(
    cfg: RuntimeConfig,
    action_id: str,
    params: Mapping[str, Any] | None = None,
    *,
    apply: bool = False,
    timeout_override: float | None = None,
) -> CommandResult:
    """Execute one discovered plugin action through the shared safety gate."""
    scan = _scan(cfg)
    action = scan.actions.get(str(action_id or "").strip())
    if action is None:
        raise UsageError(f"未找到插件动作: {action_id}")
    if action.mutating and not apply:
        raise UsageError(
            f"插件动作 {action.id} 会修改系统/设备状态，必须显式传入 --apply（Edge 中需确认）"
        )
    if action.admin and not is_admin():
        raise ElevationRequiredError(
            f"插件动作 {action.id} 需要管理员权限，请以管理员身份运行或使用 --elevate"
        )
    normalized = normalize_params(action, params)
    timeout = action.timeout_seconds
    if timeout_override is not None:
        if isinstance(timeout_override, bool) or not isinstance(timeout_override, (int, float)):
            raise UsageError("timeout 必须是数字")
        timeout = float(timeout_override)
        if not (0.1 <= timeout <= _MAX_TIMEOUT_SECONDS):
            raise UsageError(f"timeout 必须在 0.1..{_MAX_TIMEOUT_SECONDS} 之间")
    started = time.monotonic()
    run_id = f"pr_{uuid.uuid4().hex[:12]}"
    try:
        if action.runtime.get("type") == "command" and action.presentation.get("window") == "external":
            raw_result = _launch_external_action(cfg, action, normalized)
        elif action.runtime.get("type") == "python":
            raw_result = _run_python_action(cfg, action, normalized, timeout)
        else:
            raw_result = _run_command_action(cfg, action, normalized, timeout)
    except Exception as exc:  # noqa: BLE001 - record before structured error
        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        _record_plugin_run(
            cfg, action, normalized,
            run_id=run_id, apply=apply, ok=False,
            returncode=int(getattr(exc, "returncode", 5)),
            phase=str(getattr(exc, "phase", "runtime")),
            error=str(exc), text="",
            write_state=(UNCHANGED if not action.mutating else UNKNOWN),
            applied=False, duration_ms=duration_ms,
        )
        if isinstance(exc, (UsageError, RuntimeFailure, ElevationRequiredError)):
            raise
        raise RuntimeFailure(f"插件动作执行失败: {type(exc).__name__}: {exc}") from exc
    result = _normalize_action_result(action, raw_result, apply=apply)
    duration_ms = round((time.monotonic() - started) * 1000.0, 2)
    merged = dict(result.data)
    merged.setdefault("duration_ms", duration_ms)
    merged.setdefault("params", normalized)
    merged["run_id"] = run_id
    write_state = str(merged.get("write_state") or (UNCHANGED if not action.mutating else UNKNOWN))
    _record_plugin_run(
        cfg, action, normalized,
        run_id=run_id, apply=apply, ok=result.returncode == 0,
        returncode=result.returncode, phase=result.phase,
        error=result.error, text=result.text,
        write_state=write_state,
        applied=bool(merged.get("applied")),
        duration_ms=duration_ms,
    )
    return CommandResult(
        data=merged,
        text=result.text,
        returncode=result.returncode,
        phase=result.phase,
        error=result.error,
        partial=result.partial,
    )
