"""Machine-local MVP instance registry shared by CLI, Runner and Edge bridge."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import RuntimeConfig
from .errors import UsageError


def _client_settings(cfg: RuntimeConfig) -> dict[str, Any]:
    path = cfg.state_dir / "ipc_client.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _projects(project_dir: Path, limit: int = 200) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not project_dir.is_dir():
        return rows
    for path in sorted(project_dir.glob("*.xml"), key=lambda p: p.name.casefold())[:limit]:
        try:
            rows.append({"name": path.stem, "size": path.stat().st_size})
        except OSError:
            continue
    return rows


def _record(
    *,
    instance_id: str,
    name: str,
    bin_dir: str | Path,
    project_dir: str | Path,
    state_dir: str | Path,
    project: str = "",
    daemon_port: int | None = None,
) -> dict[str, Any]:
    cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)
    return {
        "id": instance_id,
        "name": name or cfg.bin_dir.name,
        "primary": instance_id == "main",
        "bin_dir": str(cfg.bin_dir),
        "project_dir": str(cfg.project_dir),
        "state_dir": str(cfg.state_dir),
        "project": str(project or ""),
        "daemon_port": daemon_port,
        "cfg": cfg,
    }


def list_instances(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    """Return the primary instance plus all registered child instances.

    Child registry entries live in the desktop client's ``ipc_client.json``
    under the primary state directory. A plain CLI/Runner installation without
    that file still has one primary instance.
    """
    raw = _client_settings(cfg)
    root_project = str(raw.get("locked_project") or "")
    root_name = str(raw.get("line_name") or "").strip() or cfg.bin_dir.name
    records = [_record(
        instance_id="main", name=root_name, bin_dir=cfg.bin_dir,
        project_dir=cfg.project_dir, state_dir=cfg.state_dir,
        project=root_project, daemon_port=raw.get("daemon_port"),
    )]
    seen = {"main", str(cfg.bin_dir.resolve()).casefold()}
    items = raw.get("instances")
    if not isinstance(items, list):
        return records
    for item in items:
        if not isinstance(item, dict):
            continue
        iid = str(item.get("id") or "").strip()
        if not iid or iid in seen or "/" in iid or "\\" in iid or ".." in iid:
            continue
        try:
            bin_dir = Path(str(item.get("bin_dir") or "")).resolve()
            if str(bin_dir).casefold() in seen:
                continue
            project_dir = Path(str(item.get("project_dir") or (bin_dir / "Project"))).resolve()
            state_dir = Path(str(item.get("state_dir") or (cfg.state_dir / "instances" / iid))).resolve()
            records.append(_record(
                instance_id=iid,
                name=str(item.get("name") or bin_dir.name),
                bin_dir=bin_dir,
                project_dir=project_dir,
                state_dir=state_dir,
                project=str(item.get("project") or item.get("locked_project") or ""),
                daemon_port=item.get("daemon_port"),
            ))
            seen.add(iid)
            seen.add(str(bin_dir).casefold())
        except (OSError, TypeError, ValueError):
            continue
    return records


def resolve_instance(cfg: RuntimeConfig, selector: str | None = None) -> dict[str, Any]:
    """Resolve an instance by exact id, case-insensitive unique name or bin dir."""
    key = str(selector or "main").strip() or "main"
    records = list_instances(cfg)
    for record in records:
        if record["id"] == key:
            return record
    folded = key.casefold()
    matches = [r for r in records if r["id"].casefold() == folded or r["name"].casefold() == folded
               or r["bin_dir"].casefold() == folded
               or (r["project"] and Path(r["project"]).stem.casefold() == Path(key).stem.casefold())]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise UsageError(f"实例名称不唯一：{key}，请使用实例 ID：" +
                         ", ".join(f"{r['id']}({r['name']})" for r in matches))
    available = ", ".join(f"{r['id']}({r['name']})" for r in records)
    raise UsageError(f"未找到本机 MVP 实例 {key!r}；可用实例：{available}")


def report_instances(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    """Bounded non-secret instance inventory for the machine Runner report."""
    rows: list[dict[str, Any]] = []
    for record in list_instances(cfg):
        item_cfg = record["cfg"]
        rows.append({
            "id": record["id"],
            "name": record["name"][:128],
            "primary": record["primary"],
            "bin_dir": record["bin_dir"],
            "project_dir": record["project_dir"],
            "project": record["project"][:200],
            "daemon_port": record["daemon_port"],
            "mvp_installed": item_cfg.exe_path.is_file(),
            "projects": _projects(item_cfg.project_dir),
        })
    return rows
