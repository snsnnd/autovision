"""CLI handlers for drop-in external tool plugins (``plugin`` domain)."""

from __future__ import annotations

from typing import Any

from .. import plugins as plugins_mod
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError


def plugin_list(cfg: RuntimeConfig) -> CommandResult:
    """List discovered plugins and their actions (read-only)."""
    data = plugins_mod.list_plugins(cfg)
    lines = []
    for plugin in data["plugins"]:
        action_text = ", ".join(f"{a['id']}@{plugin['version']}" for a in plugin["actions"])
        text = f"{plugin['id']} [{plugin['category']}] {plugin['name']} ({plugin['version']}): {action_text}"
        if plugin.get("description"):
            text += f" - {plugin['description']}"
        lines.append(text)
    if not lines:
        lines.append("(未发现外挂插件)")
    for error in data["errors"]:
        lines.append(f"WARN {error.get('path')}: {error.get('error')}")
    return CommandResult(data=data, text="\n".join(lines))


def plugin_show(cfg: RuntimeConfig, target: str) -> CommandResult:
    """Show plugin/action metadata and parameter schema (read-only)."""
    data = plugins_mod.show_plugin(cfg, target)
    plugin = data.get("plugin") or {}
    action = data.get("action")
    lines = [f"plugin {plugin.get('id', '')} ({plugin.get('version', '')}) [{plugin.get('category', '')}]"]
    if plugin.get("description"):
        lines.append(f"  {plugin['description']}")
    if action:
        lines.append(
            f"  action {action['id']}: {action['name']} "
            f"mutating={action['mutating']} admin={action['admin']} timeout={action['timeout_seconds']}s"
        )
        if action.get("description"):
            lines.append(f"    {action['description']}")
        props = (action.get("params") or {}).get("properties") or {}
        if props:
            lines.append("    params:")
            for name, spec in props.items():
                lines.append(f"      {name}: {spec.get('type', 'string')} ({spec.get('title', name)})")
    else:
        for item in plugin.get("actions") or []:
            lines.append(
                f"  {item['id']}: {item['name']} mutating={item['mutating']} admin={item['admin']}"
            )
    return CommandResult(data=data, text="\n".join(lines))


def plugin_validate(cfg: RuntimeConfig) -> CommandResult:
    """Validate plugin manifests and handler declarations (read-only)."""
    data = plugins_mod.validate_plugins(cfg)
    errors = data.get("errors") or []
    if errors:
        lines = [f"插件校验失败: {len(errors)} 项问题"]
        lines.extend(f"  {item.get('path')}: {item.get('error')}" for item in errors)
        return CommandResult(
            data=data,
            text="\n".join(lines),
            returncode=1,
            phase="check",
            error=f"{len(errors)} plugin validation issue(s)",
        )
    lines = [
        f"插件校验通过: plugins={data['plugin_count']} actions={data['action_count']} "
        f"roots={len(data.get('roots') or [])}"
    ]
    return CommandResult(data=data, text="\n".join(lines))


def _parse_params_json(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if str(raw).strip() == "-":
        from ..envelope import read_stdin_text

        raw = read_stdin_text("params JSON")
    import json

    try:
        value = json.loads(str(raw))
    except ValueError as exc:
        raise UsageError(f"--params-json 不是合法 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise UsageError("--params-json 必须是 JSON 对象")
    return value


def plugin_run(
    cfg: RuntimeConfig,
    action: str,
    *,
    param_items: list[str] | None = None,
    params_json: str | None = None,
    apply: bool = False,
    timeout: float | None = None,
) -> CommandResult:
    """Execute one plugin action; mutating actions require explicit ``apply``."""
    resolved = plugins_mod.resolve_action(cfg, action)
    params = _parse_params_json(params_json)
    params.update(plugins_mod.parse_cli_params(resolved, param_items))
    return plugins_mod.run_action(
        cfg,
        action,
        params,
        apply=bool(apply),
        timeout_override=timeout,
    )


def plugin_market(
    cfg: RuntimeConfig,
    *,
    query: str | None = None,
    category: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Browse the remote Hub plugin marketplace (read-only)."""
    from .. import hub_client as hc

    client = hc.HubClient.from_config(
        cfg, server=server, token=token, require_auth=True, timeout=timeout
    )
    page = client.list_plugin_market(query=query, category=category, limit=limit, cursor=cursor)
    items = page.get("items") if isinstance(page.get("items"), list) else []
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else {}
        actions = manifest.get("actions") if isinstance(manifest.get("actions"), list) else []
        flags = []
        if any(isinstance(a, dict) and a.get("mutating") for a in actions):
            flags.append("mutating")
        if any(isinstance(a, dict) and a.get("admin") for a in actions):
            flags.append("admin")
        if any(isinstance(a, dict) and isinstance(a.get("presentation"), dict)
               and a["presentation"].get("window") in ("detached", "external") for a in actions):
            flags.append("window")
        lines.append(
            f"{item.get('id')}@{item.get('latest_version')} [{item.get('category', '')}] "
            f"{item.get('name', '')} actions={len(actions)}"
            + (f" ({','.join(flags)})" if flags else "")
            + (f" - {item.get('description')}" if item.get("description") else "")
        )
    if not lines:
        lines.append("(Hub 插件市场没有匹配插件)")
    data = {
        "hub_server": client.server_url,
        "query": query or "",
        "category": category or "",
        "items": items,
        "next_cursor": page.get("next_cursor"),
    }
    if page.get("next_cursor"):
        lines.append(f"next_cursor={page.get('next_cursor')}")
    return CommandResult(data=data, text="\n".join(lines))


def plugin_publish(
    cfg: RuntimeConfig,
    plugin_dir: str,
    *,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
) -> CommandResult:
    """Pack a local plugin directory and optionally upload it to the Hub market."""
    import hashlib
    from pathlib import Path
    from .. import hub_client as hc
    from .. import plugin_market as market

    metadata, package = market.pack_plugin_directory(plugin_dir)
    sha256 = hashlib.sha256(package).hexdigest().lower()
    settings = hc.load_hub_settings(cfg, server_override=server, token_override=token)
    if not settings.server_url:
        raise UsageError("尚未配置 Hub 服务地址，请先运行 `hub auth --server <url> ... --apply`")
    data = {
        "applied": bool(apply),
        "effect_tier": "applied_to_hub" if apply else "previewed",
        "persisted_to_disk": False,
        "hub_server": settings.server_url,
        "plugin": {
            "id": metadata["id"],
            "name": metadata["name"],
            "version": metadata["version"],
            "description": metadata["description"],
            "category": metadata["category"],
            "actions": metadata["actions"],
        },
        "package_size": len(package),
        "sha256": sha256,
        "file_count": metadata["file_count"],
    }
    if not apply:
        return CommandResult(
            data=data,
            text=(
                f"预览发布插件 {metadata['id']}@{metadata['version']} "
                f"({len(package)} bytes, sha256={sha256[:16]}…) 到 {settings.server_url}；加 --apply 上传"
            ),
        )
    client = hc.HubClient.from_config(
        cfg, server=server, token=token, require_auth=True, timeout=timeout
    )
    published = client.publish_plugin_package(package)
    data["plugin"] = published
    data["published"] = published
    return CommandResult(
        data=data,
        text=f"已发布插件 {metadata['id']}@{metadata['version']} -> {settings.server_url}",
    )


def plugin_install(
    cfg: RuntimeConfig,
    spec: str,
    *,
    version: str | None = None,
    dest: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
    replace: bool = False,
) -> CommandResult:
    """Preview or install a plugin package from the Hub marketplace."""
    from pathlib import Path
    from .. import hub_client as hc
    from .. import plugin_market as market

    dest_root = Path(dest).expanduser().resolve() if dest else plugins_mod.default_install_dir(cfg)
    client = hc.HubClient.from_config(
        cfg, server=server, token=token, require_auth=True, timeout=timeout
    )
    detail, version_obj = market.resolve_market_plugin(client, spec, version_override=version)
    plugin_id = str(detail.get("id") or version_obj.get("plugin_id"))
    plugin_version = str(version_obj.get("version"))
    target = dest_root / plugin_id
    existing = market.installed_version(target) if target.exists() else None
    data = {
        "applied": False,
        "effect_tier": "previewed",
        "persisted_to_disk": False,
        "hub_server": client.server_url,
        "plugin_id": plugin_id,
        "version": plugin_version,
        "sha256": version_obj.get("sha256"),
        "size": version_obj.get("size"),
        "dest": str(target),
        "existing_version": existing,
        "current": existing,
        "manifest": version_obj.get("manifest"),
    }
    if not apply:
        action = "安装" if existing is None else "更新"
        return CommandResult(
            data=data,
            text=(
                f"预览{action}插件 {plugin_id}@{plugin_version} -> {target}"
                + (f"（当前 {existing}）" if existing else "")
                + "；加 --apply 下载并安装"
            ),
        )
    if existing == plugin_version and not replace:
        data.update({
            "already_installed": True,
            "changed": False,
            "effect_tier": "noop",
            "current": existing,
        })
        return CommandResult(
            data=data,
            text=f"插件 {plugin_id}@{plugin_version} 已安装，无需变更: {target}",
        )
    package = client.download_plugin_package(
        plugin_id, plugin_version, expected_sha256=str(version_obj.get("sha256") or "")
    )
    result = market.install_package_bytes(
        package,
        {"id": plugin_id, "version": plugin_version, "sha256": version_obj.get("sha256")},
        dest_root=dest_root,
        replace=replace,
        source={"hub_server": client.server_url, "source": "hub-market"},
    )
    changed = bool(result.get("changed"))
    data.update(result)
    data.update({
        "applied": changed,
        "effect_tier": "applied_to_disk" if changed else "noop",
        "persisted_to_disk": changed,
        "changed": changed,
        "existing_version": existing,
        "current": plugin_version if changed else existing,
    })
    if not changed:
        return CommandResult(
            data=data,
            text=f"插件 {plugin_id}@{plugin_version} 已安装，无需变更: {result.get('dir')}",
        )
    return CommandResult(
        data=data,
        text=f"{'已更新' if existing else '已安装'}插件 {plugin_id}@{plugin_version} -> {result.get('dir')}",
    )


def plugin_update(
    cfg: RuntimeConfig,
    spec: str,
    *,
    version: str | None = None,
    dest: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
) -> CommandResult:
    """Preview or update an installed plugin from the Hub marketplace."""
    return plugin_install(
        cfg,
        spec,
        version=version,
        dest=dest,
        server=server,
        token=token,
        timeout=timeout,
        apply=apply,
        replace=True,
    )


def plugin_uninstall(
    cfg: RuntimeConfig,
    plugin_id: str,
    *,
    dest: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Preview or remove a locally installed plugin directory."""
    from pathlib import Path
    from .. import plugin_market as market

    dest_root = Path(dest).expanduser().resolve() if dest else plugins_mod.default_install_dir(cfg)
    target = dest_root / plugin_id
    current = market.installed_version(target) if target.exists() else None
    data = {
        "applied": False,
        "effect_tier": "previewed",
        "persisted_to_disk": False,
        "plugin_id": plugin_id,
        "dest": str(target),
        "installed": target.exists(),
        "version": current,
    }
    if not apply:
        return CommandResult(
            data=data,
            text=(
                f"预览卸载插件 {plugin_id}（{current or '未安装'}）: {target}；加 --apply 删除"
            ),
        )
    result = market.uninstall_plugin_dir(plugin_id, dest_root)
    changed = bool(result.get("changed"))
    data.update(result)
    data.update({
        "applied": changed,
        "effect_tier": "applied_to_disk" if changed else "noop",
        "persisted_to_disk": changed,
    })
    return CommandResult(
        data=data,
        text=(f"已卸载插件 {plugin_id} -> {target}" if changed else f"插件 {plugin_id} 未安装，无变化"),
    )
