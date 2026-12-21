"""Hub private repository, knowledge base, and project asset bridge (`hub`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from .. import hub_bundle as hb
from .. import hub_client as hc
from .. import hub_runner as hr
from .. import hub_ssh as hssh
from .. import ssh_relay
from .. import workspace as ws
from ..config import RuntimeConfig
from ..envelope import CommandResult, read_stdin_text
from ..errors import CheckFailed, CliError, UsageError


def _parse_kv_pairs(items: Sequence[str] | None, *, flag: str = "--label") -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items or ():
        s = str(raw or "").strip()
        if "=" not in s:
            raise UsageError(f"{flag} 需要使用 key=value 格式: {raw!r}")
        k, v = s.split("=", 1)
        key = k.strip()
        if not key:
            raise UsageError(f"{flag} 键名不能为空: {raw!r}")
        out[key] = v.strip()
    return out


def _client_from_args(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    token: str | None = None,
    require_auth: bool = True,
    timeout: float = 30.0,
) -> tuple[hc.HubClient, hc.HubSettings]:
    settings = hc.load_hub_settings(cfg, server_override=server, token_override=token)
    client = hc.HubClient.from_config(
        cfg,
        server=server,
        token=token,
        require_auth=require_auth,
        timeout=timeout,
    )
    return client, settings


def hub_auth(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    username: str | None = None,
    password_stdin: bool = False,
    token: str | None = None,
    token_stdin: bool = False,
    default_project: str | None = None,
    deps_repo: str | None = None,
    index_repo: str | None = None,
    clear: bool = False,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Configure Hub server URL, credentials (login or token), and default repo settings."""
    if token and token_stdin:
        raise UsageError("--token 与 --token-stdin 不能同时使用")
    if (username or password_stdin) and (token or token_stdin):
        raise UsageError("--username/--password-stdin 与 --token/--token-stdin 不能同时使用")
    if password_stdin and not username:
        raise UsageError("使用 --password-stdin 时必须同时提供 --username")

    current = hc.load_hub_settings(cfg)
    cfg_path = hc.hub_config_path(cfg)

    if clear:
        if not apply:
            return CommandResult(
                data={
                    "applied": False,
                    "effect_tier": "previewed",
                    "persisted_to_disk": False,
                    "action": "clear",
                    "config_path": str(cfg_path),
                    "current": current.public_summary(config_path=cfg_path),
                },
                text=f"预览清空 Hub 配置: {cfg_path}",
            )
        if cfg_path.is_file():
            cfg_path.unlink()
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_disk",
                "persisted_to_disk": True,
                "action": "clear",
                "config_path": str(cfg_path),
            },
            text=f"已清空 Hub 配置: {cfg_path}",
        )

    next_server = hc.normalize_server_url(server) if server else current.server_url
    if not next_server:
        raise UsageError("请指定 --server <url>（或在已有配置基础上更新其他项）")

    next_token = current.token
    next_ttype = current.token_type
    next_user = current.username
    next_expires = current.expires_at
    next_proj_id = current.default_project_id
    next_proj_slug = current.default_project_slug
    next_deps_repo = deps_repo if deps_repo is not None else current.deps_repo_id
    next_index_repo = index_repo if index_repo is not None else current.index_repo_id

    if token_stdin:
        raw_tok = read_stdin_text("令牌").strip()
        if not raw_tok:
            raise UsageError("从 stdin 读取到的令牌为空")
        next_token = raw_tok
        next_ttype = hc.infer_token_type(raw_tok)
        next_user = None
        next_expires = None
    elif token is not None:
        raw_tok = token.strip()
        if not raw_tok:
            raise UsageError("--token 不能为空")
        next_token = raw_tok
        next_ttype = hc.infer_token_type(raw_tok)
        next_user = None
        next_expires = None
    elif username and not password_stdin:
        raise UsageError("通过用户名登录 Hub 请同时传 --password-stdin 从标准输入读取密码")

    if default_project is not None:
        if hc.is_uuid(default_project):
            next_proj_id = default_project.strip()
            next_proj_slug = None
        else:
            next_proj_id = None
            next_proj_slug = default_project.strip() or None

    if not apply:
        preview = hc.HubSettings(
            server_url=next_server,
            token=next_token,
            token_type="user" if password_stdin else next_ttype,
            username=username or next_user,
            expires_at=next_expires,
            default_project_id=next_proj_id,
            default_project_slug=next_proj_slug,
            deps_repo_id=next_deps_repo,
            index_repo_id=next_index_repo,
        )
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_disk": False,
                "login_pending": bool(password_stdin),
                "settings": preview.public_summary(config_path=cfg_path),
            },
            text=f"预览写入 Hub 配置: {next_server} -> {cfg_path}",
        )

    if password_stdin and username:
        password = read_stdin_text("密码").rstrip("\r\n")
        if not password:
            raise UsageError("从 stdin 读取到的密码不能为空")
        login_client = hc.HubClient(next_server, timeout=timeout)
        login_res = login_client.login(username, password)
        next_token = str(login_res["access_token"])
        next_ttype = "user"
        user_obj = login_res.get("user") if isinstance(login_res.get("user"), dict) else {}
        next_user = str(user_obj.get("username") or username)
        next_expires = str(login_res.get("expires_at") or "") or None

    # Resolve project/repo defaults to canonical UUIDs when possible and authenticated
    if next_token and (default_project is not None or deps_repo is not None or index_repo is not None):
        probe_client = hc.HubClient(next_server, token=next_token, timeout=timeout)
        if default_project is not None:
            proj_obj = probe_client.resolve_project(default_project)
            next_proj_id = str(proj_obj["id"])
            next_proj_slug = str(proj_obj.get("slug") or "") or None
        if deps_repo is not None and deps_repo.strip():
            d_repo = probe_client.resolve_repository(deps_repo, project_ref=next_proj_id or default_project)
            next_deps_repo = str(d_repo["id"])
        if index_repo is not None and index_repo.strip():
            i_repo = probe_client.resolve_repository(index_repo, project_ref=next_proj_id or default_project)
            next_index_repo = str(i_repo["id"])

    saved = hc.HubSettings(
        server_url=next_server,
        token=next_token,
        token_type=next_ttype,
        username=next_user,
        expires_at=next_expires,
        default_project_id=next_proj_id,
        default_project_slug=next_proj_slug,
        deps_repo_id=next_deps_repo,
        index_repo_id=next_index_repo,
    )
    saved_path = hc.save_hub_settings(cfg, saved)
    summary = saved.public_summary(config_path=saved_path)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_disk",
            "persisted_to_disk": True,
            "settings": summary,
        },
        text=f"已保存 Hub 配置: {next_server} ({summary['token_type'] or 'no-token'}) -> {saved_path}",
    )


def hub_status(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    token: str | None = None,
    check: bool = False,
    timeout: float = 30.0,
) -> CommandResult:
    """Show local Hub configuration and optionally probe live server health & identity."""
    settings = hc.load_hub_settings(cfg, server_override=server, token_override=token)
    summary = settings.public_summary(config_path=hc.hub_config_path(cfg))
    data: dict[str, Any] = {"settings": summary}

    if not check:
        lines = [
            f"Hub 配置: server={summary['server_url'] or '(未配置)'} "
            f"auth={'yes' if summary['authenticated'] else 'no'} "
            f"type={summary['token_type'] or '-'}"
        ]
        return CommandResult(data=data, text="\n".join(lines))

    client = hc.HubClient.from_config(cfg, server=server, token=token, require_auth=False, timeout=timeout)
    health = client.health()
    data["health"] = health
    ready_ok = bool((health.get("ready") or {}).get("status") == "ready" or (health.get("ready") or {}).get("ready") is True)
    data["health_ready"] = ready_ok

    if settings.token:
        try:
            me = client.whoami()
            data["me"] = me
            data["identity_ok"] = True
        except CliError as exc:
            data["identity_ok"] = False
            data["identity_error"] = str(exc)
    else:
        data["identity_ok"] = False

    ok_overall = bool(ready_ok and (not settings.token or data.get("identity_ok")))
    if not ok_overall:
        return CommandResult(
            data=data,
            text=f"Hub 探测未就绪: {settings.server_url} ready={ready_ok} identity={data.get('identity_ok')}",
            returncode=1,
            phase="check",
            error="Hub 服务或认证状态未就绪",
        )
    return CommandResult(
        data=data,
        text=f"Hub 在线就绪: {settings.server_url} (identity_ok={data['identity_ok']})",
    )


def hub_projects(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List accessible projects on Hub."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    items = client.list_projects()
    lines = [f"{p.get('slug', '-'):24s} {p.get('id')}  {p.get('name', '')}" for p in items]
    return CommandResult(
        data={"count": len(items), "projects": items},
        text="\n".join(lines) or "(无可访问 Hub 工程)",
    )


def hub_repos(
    cfg: RuntimeConfig,
    *,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List repositories in a Hub project (or across all accessible projects)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repos: list[dict[str, Any]] = []
    if proj_ref:
        proj = client.resolve_project(proj_ref)
        for r in client.list_repositories(str(proj["id"])):
            repos.append({**r, "project_slug": proj.get("slug"), "project_name": proj.get("name")})
    else:
        for proj in client.list_projects():
            for r in client.list_repositories(str(proj["id"])):
                repos.append({**r, "project_slug": proj.get("slug"), "project_name": proj.get("name")})

    lines = [
        f"{(r.get('project_slug') or '-')}/{r.get('slug', '-'):24s} [{r.get('state', '-')}] {r.get('id')}  {r.get('name', '')}"
        for r in repos
    ]
    return CommandResult(
        data={"count": len(repos), "repositories": repos},
        text="\n".join(lines) or "(无仓库)",
    )


def hub_search(
    cfg: RuntimeConfig,
    query: str,
    *,
    repo: str | None = None,
    project_hub: str | None = None,
    limit: int = 20,
    max_repos: int = 20,
    compact: bool = False,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Search `.hub/knowledge/` in one repo or aggregate hits across accessible vision repos."""
    q = str(query or "").strip()
    if not q:
        raise UsageError("检索关键词不能为空")
    if limit < 1 or limit > 50:
        raise UsageError("--limit 必须在 1 到 50 之间")

    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug

    if repo:
        repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
        res = client.knowledge_search(str(repo_obj["id"]), query=q, limit=limit)
        hits = [
            {
                "repository_id": repo_obj["id"],
                "repository_slug": repo_obj.get("slug"),
                "repository_name": repo_obj.get("name"),
                **h,
            }
            for h in (res.get("hits") or [])
        ]
        if compact:
            hits = [
                {
                    "repository_slug": h["repository_slug"],
                    "path": h["path"],
                    "title": h["title"],
                    "score": h["score"],
                    "source_oid": h["source_oid"],
                }
                for h in hits
            ]
        lines = [
            f"[{h.get('repository_slug')}] {h['path']} ({h['title']}) score={h['score']}"
            for h in hits
        ]
        return CommandResult(
            data={
                "scope": "repository",
                "query": q,
                "status": res.get("status"),
                "indexed_oid": res.get("indexed_oid"),
                "repository": {"id": repo_obj["id"], "slug": repo_obj.get("slug"), "name": repo_obj.get("name")},
                "count": len(hits),
                "hits": hits,
            },
            text="\n".join(lines) or f"未命中关键词 {q!r} (status={res.get('status')})",
        )

    # Cross-repo search: try Hub global `/api/v1/knowledge/search` first; fall back to multi-repo fan-out on older Hub builds (404)
    if not project_hub and not settings.index_repo_id:
        try:
            g_res = client.global_knowledge_search(query=q, limit=limit)
            hits = list(g_res.get("hits") or [])
            if compact:
                hits = [
                    {
                        "repository_id": h["repository_id"],
                        "repository_slug": h["repository_slug"],
                        "path": h["path"],
                        "title": h["title"],
                        "score": h["score"],
                        "source_oid": h["source_oid"],
                    }
                    for h in hits
                ]
            lines = [
                f"[{h.get('repository_slug')}] {h['path']} ({h['title']}) score={h['score']}"
                for h in hits
            ]
            return CommandResult(
                data={
                    "scope": "global",
                    "query": q,
                    "limit": g_res.get("limit", limit),
                    "count": len(hits),
                    "hits": hits,
                },
                text="\n".join(lines) or f"全库未命中关键词 {q!r}",
            )
        except UsageError as exc:
            if exc.code != "HUB_NOT_FOUND":
                raise

    # Scoped search: dedicated index_repo_id or repositories under one Hub project
    target_repos: list[dict[str, Any]] = []
    if settings.index_repo_id and not project_hub:
        target_repos.append(client.get_repository(settings.index_repo_id))
    elif proj_ref:
        proj = client.resolve_project(proj_ref)
        for r in client.list_repositories(str(proj["id"])):
            target_repos.append({**r, "project_slug": proj.get("slug")})
    else:
        for proj in client.list_projects():
            for r in client.list_repositories(str(proj["id"])):
                target_repos.append({**r, "project_slug": proj.get("slug")})

    truncated_repos = len(target_repos) > max_repos
    target_repos = target_repos[: max(1, max_repos)]

    merged_hits: list[dict[str, Any]] = []
    searched_repos: list[dict[str, Any]] = []
    skipped_repos: list[dict[str, Any]] = []
    for r in target_repos:
        rid = str(r["id"])
        try:
            res = client.knowledge_search(rid, query=q, limit=limit)
            searched_repos.append({
                "id": rid,
                "slug": r.get("slug"),
                "status": res.get("status"),
                "hits_count": len(res.get("hits") or []),
            })
            for h in res.get("hits") or []:
                merged_hits.append({
                    "repository_id": rid,
                    "repository_slug": r.get("slug"),
                    "repository_name": r.get("name"),
                    "project_slug": r.get("project_slug"),
                    **h,
                })
        except CliError as exc:
            skipped_repos.append({
                "id": rid,
                "slug": r.get("slug"),
                "code": exc.code,
                "error": str(exc),
            })

    merged_hits.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    merged_hits = merged_hits[:limit]
    if compact:
        merged_hits = [
            {
                "repository_id": h["repository_id"],
                "repository_slug": h["repository_slug"],
                "path": h["path"],
                "title": h["title"],
                "score": h["score"],
                "source_oid": h["source_oid"],
            }
            for h in merged_hits
        ]

    lines = [
        f"[{h.get('repository_slug')}] {h['path']} ({h['title']}) score={h['score']}"
        for h in merged_hits
    ]
    return CommandResult(
        data={
            "scope": "multi_repository",
            "query": q,
            "searched_count": len(searched_repos),
            "skipped_count": len(skipped_repos),
            "truncated_repos": truncated_repos,
            "searched_repos": searched_repos,
            "skipped_repos": skipped_repos,
            "count": len(merged_hits),
            "hits": merged_hits,
        },
        text="\n".join(lines) or f"在 {len(searched_repos)} 个仓库中未命中关键词 {q!r}",
        partial=bool(skipped_repos and merged_hits),
    )


def hub_knowledge_tree(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List `.hub/knowledge/` navigation tree for a Hub repository."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
    tree = client.knowledge_tree(str(repo_obj["id"]), ref=ref)
    items = tree.get("items") or []
    lines = [f"{it.get('size', 0):6d}  {it.get('path')}" for it in items]
    return CommandResult(
        data={"repository": {"id": repo_obj["id"], "slug": repo_obj.get("slug")}, **tree},
        text="\n".join(lines) or "(知识库为空)",
    )


def hub_knowledge_page(
    cfg: RuntimeConfig,
    repo: str,
    *,
    path: str,
    project_hub: str | None = None,
    ref: str | None = None,
    oid: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Read a Markdown knowledge page from Hub by path + ref or OID."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
    page = client.knowledge_page(str(repo_obj["id"]), path=path, ref=ref, oid=oid)
    return CommandResult(
        data={"repository": {"id": repo_obj["id"], "slug": repo_obj.get("slug")}, **page},
        text=str(page.get("content") or ""),
    )


def hub_publish(
    cfg: RuntimeConfig,
    project: str,
    *,
    repo: str,
    project_hub: str | None = None,
    create_repo: bool = False,
    branch: str | None = None,
    message: str | None = None,
    goal: str | None = None,
    env_root: str | None = None,
    target_platform: str | None = None,
    target_labels: Sequence[str] | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Package a local vision project into standard Hub layout and preview/commit it."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    is_agent = (settings.token_type or hc.infer_token_type(client.token)) == "agent"
    parsed_labels = _parse_kv_pairs(target_labels, flag="--target-label")
    data = hb.publish_project_to_hub(
        cfg,
        client,
        project,
        repo_ref=repo,
        project_hub=proj_ref,
        create_repo=create_repo,
        branch=branch,
        message=message,
        goal=goal,
        env_root=env_root,
        platform=target_platform,
        labels=parsed_labels,
        is_agent_token=is_agent,
        apply=apply,
    )
    verb = "已发布到 Hub" if data.get("applied") else "预览发布到 Hub"
    return CommandResult(
        data=data,
        text=f"{verb}: {data['project']} -> {data.get('branch')} (changes={data.get('changes_count', 0)})",
    )


def hub_pull(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    as_name: str | None = None,
    overwrite: bool = False,
    with_memos: bool = True,
    with_deps: bool = False,
    deps_repo: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Pull a vision project snapshot from Hub, check/sync DLL deps, and import locally."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    effective_deps_repo = deps_repo or settings.deps_repo_id
    data = hb.pull_project_from_hub(
        cfg,
        client,
        repo,
        project_hub=proj_ref,
        ref=ref,
        as_name=as_name,
        overwrite=overwrite,
        with_memos=with_memos,
        with_deps=with_deps,
        deps_repo_ref=effective_deps_repo,
        apply=apply,
    )
    verb = "已拉取并导入" if data.get("applied") else "预览拉取导入"
    return CommandResult(
        data=data,
        text=f"{verb}: {data.get('project')} <- {data['repository']['slug']}@{data['repository']['ref']}",
    )


def hub_deps_publish(
    cfg: RuntimeConfig,
    files: Sequence[str],
    *,
    repo: str | None = None,
    project_hub: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
) -> CommandResult:
    """Upload shared DLL dependencies to Hub attachment storage and update `deps-manifest.json`."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    target_repo = repo or settings.deps_repo_id
    if not target_repo:
        raise UsageError("请通过 --repo 指定共享依赖仓库，或在 `hub auth --deps-repo` 中配置默认依赖仓库")
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    data = hb.publish_deps_to_hub(
        client,
        files,
        repo_ref=target_repo,
        project_hub=proj_ref,
        branch=branch,
        message=message,
        apply=apply,
    )
    verb = "已上传依赖到 Hub" if data.get("applied") else "预览上传依赖"
    return CommandResult(
        data=data,
        text=f"{verb}: {len(data.get('items') or [])} 个文件 -> {data['repository']['slug']}",
    )


def hub_runtime_publish(
    cfg: RuntimeConfig,
    source_root: str,
    *,
    repo: str | None = None,
    project_hub: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    profile: str = "minimal",
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
    repack: bool = False,
) -> CommandResult:
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    target_repo = repo or settings.deps_repo_id
    if not target_repo:
        raise UsageError("请通过 --repo 指定运行时仓库")
    data = hb.publish_runtime_to_hub(client, source_root, repo_ref=target_repo, project_hub=project_hub,
                                     branch=branch, message=message, profile=profile, apply=apply,
                                     repack=repack)
    summary = data.get("upload_summary") or {}
    text = (
        f"运行时制品{'已发布' if apply else '预览发布'} ({data.get('profile', profile)}): "
        f"{data.get('delivery_id')} changed={data.get('changed')} "
        f"upload={summary.get('pending_upload_files', 0)} "
        f"skip={summary.get('skipped_unchanged', 0)} "
        f"saved={summary.get('bytes_saved', 0)}B"
    )
    return CommandResult(data=data, text=text)


def hub_runtime_pull(
    cfg: RuntimeConfig,
    repo: str,
    *,
    target_dir: str,
    project_hub: str | None = None,
    ref: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
) -> CommandResult:
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    data = hb.pull_runtime_from_hub(client, repo, target_dir=target_dir, project_hub=project_hub,
                                    ref=ref, apply=apply)
    return CommandResult(data=data, text=f"运行时制品{'已拉取' if apply else '预览拉取'}: {data.get('delivery_id')}")


def hub_assemble(
    cfg: RuntimeConfig,
    *,
    project_dir: str,
    runtime_dir: str,
    target_dir: str,
    environment: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Combine already-pulled project/runtime trees into an isolated Workspace."""
    import json
    project_root = Path(project_dir).resolve()
    runtime_root = Path(runtime_dir).resolve()
    target = Path(target_dir).resolve()
    if not project_root.is_dir() or not runtime_root.is_dir():
        raise UsageError("project-dir 和 runtime-dir 都必须是已存在的目录")
    env_decl = None
    if environment:
        import json
        env_path = Path(environment).resolve()
        if not env_path.is_file():
            raise UsageError(f"环境声明不存在: {env_path}")
        env_decl = json.loads(env_path.read_text(encoding="utf-8"))
        if not isinstance(env_decl, dict):
            raise UsageError("环境声明必须是 JSON 对象")
    manifest = ws.build_workspace_manifest(
        directories={"project": project_root, "dependencies": runtime_root},
        categories=("project", "dependencies"),
        environment=env_decl,
    )
    plan = ws.plan_workspace(manifest, target)
    result: dict[str, Any] = {
        "applied": False, "effect_tier": "previewed", "persisted_to_disk": False,
        "project": {"root": str(project_root), "file_count": sum(1 for x in manifest["files"] if x["category"] == "project")},
        "runtime": {"root": str(runtime_root), "file_count": sum(1 for x in manifest["files"] if x["category"] == "dependencies")},
        "workspace": {"target_dir": str(target), "delivery_id": manifest.get("delivery_id"), "plan": plan},
        "acceptance": {"next": "project acceptance <project> --workspace <workspace>"},
    }
    if not apply:
        return CommandResult(data=result, text=json.dumps(result, ensure_ascii=False, indent=2))
    import json
    from .. import xml_store as xs
    xs.assert_no_holders()
    created = ws.create_workspace(manifest, target, apply=True)
    result.update(applied=True, effect_tier="applied_to_disk", persisted_to_disk=True)
    result["workspace"]["create"] = created
    result["workspace"]["verify"] = ws.verify_workspace(target, manifest=manifest, apply=False)
    return CommandResult(data=result, text=json.dumps(result, ensure_ascii=False, indent=2))


def hub_deps_sync(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    repo: str | None = None,
    project_hub: str | None = None,
    ref: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 60.0,
    apply: bool = False,
) -> CommandResult:
    """Check and optionally download missing `Com_dll` files from Hub shared dependency repo."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    target_repo = repo or settings.deps_repo_id
    if not target_repo:
        raise UsageError("请通过 --repo 指定共享依赖仓库，或在 `hub auth --deps-repo` 中配置默认依赖仓库")
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    data = hb.sync_deps_from_hub(
        cfg,
        client,
        repo_ref=target_repo,
        project=project,
        project_hub=proj_ref,
        ref=ref,
        apply=apply,
    )
    verb = "已同步缺失依赖" if data.get("applied") else "预览依赖同步"
    return CommandResult(
        data=data,
        text=f"{verb}: 待处理 {len(data.get('actions') or [])} 项 -> {data['com_dll_dir']}",
    )


def hub_runners(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List registered Hub Runners (requires admin)."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    items = client.list_runners()
    lines = [
        f"{r.get('name', '-'):22s} [{r.get('status', '-')}] platform={r.get('platform') or '-':12s} "
        f"labels={r.get('labels') or {}} id={r.get('id')}"
        for r in items
    ]
    return CommandResult(
        data={"count": len(items), "runners": items},
        text="\n".join(lines) or "(无已注册 Runner)",
    )


def hub_runner_register(
    cfg: RuntimeConfig,
    name: str,
    *,
    platform: str = "",
    labels: Sequence[str] | None = None,
    save: bool = False,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Register a Hub Runner (admin) and optionally save its `hub_runner_*` credential locally."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise UsageError("Runner 名称不能为空")
    parsed_labels = _parse_kv_pairs(labels, flag="--label")
    cfg_path = hc.hub_runner_config_path(cfg)

    if not apply:
        settings = hc.load_hub_settings(cfg, server_override=server, token_override=token)
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "persisted_to_disk": False,
                "name": clean_name,
                "platform": platform.strip(),
                "labels": parsed_labels,
                "save_local": bool(save),
                "runner_config_path": str(cfg_path) if save else None,
                "server_url": settings.server_url,
            },
            text=f"预览注册 Runner: {clean_name} (platform={platform or '-'}, labels={parsed_labels})",
        )

    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    created = client.create_runner(name=clean_name, platform=platform.strip(), labels=parsed_labels)
    runner_token = str(created.get("access_token") or "")
    saved_summary: dict[str, Any] | None = None
    if save and runner_token:
        rs = hc.RunnerSettings(
            server_url=client.server_url,
            runner_id=str(created.get("id") or ""),
            name=str(created.get("name") or clean_name),
            token=runner_token,
            platform=str(created.get("platform") or platform.strip()),
            labels=created.get("labels") if isinstance(created.get("labels"), dict) else parsed_labels,
        )
        saved_path = hc.save_runner_settings(cfg, rs)
        saved_summary = rs.public_summary(config_path=saved_path)

    out_data: dict[str, Any] = {
        "applied": True,
        "effect_tier": "applied_to_hub",
        "persisted_to_hub": True,
        "persisted_to_disk": bool(save and saved_summary),
        "runner": {k: v for k, v in created.items() if k != "access_token"},
        "token_masked": hc.mask_token(runner_token),
        "saved_runner_config": saved_summary,
    }
    if not save:
        # Only expose one-time token in output if caller did not persist it locally
        out_data["access_token"] = runner_token
    return CommandResult(
        data=out_data,
        text=f"已注册 Runner: {clean_name} (id={created.get('id')}, saved_local={bool(saved_summary)})",
    )


def hub_runner_update(
    cfg: RuntimeConfig,
    runner_id: str,
    *,
    name: str | None = None,
    platform: str | None = None,
    labels: Sequence[str] | None = None,
    clear_labels: bool = False,
    max_concurrency: int | None = None,
    status: str | None = None,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Update Runner routing labels/name/platform/status with If-Match CAS."""
    clean_id = str(runner_id or "").strip()
    if not clean_id:
        raise UsageError("Runner ID 不能为空")
    if clear_labels and labels:
        raise UsageError("--clear-labels 不能与 --label 同时使用")
    parsed_labels: dict[str, str] | None = None
    if clear_labels:
        parsed_labels = {}
    elif labels is not None:
        parsed_labels = _parse_kv_pairs(labels, flag="--label")
    if max_concurrency is not None and not 1 <= int(max_concurrency) <= 64:
        raise UsageError("--max-concurrency 必须在 1–64 之间")
    if status is not None and status not in ("ready", "draining", "disabled"):
        raise UsageError("--status 必须为 ready/draining/disabled")
    patch: dict[str, Any] = {}
    if name is not None:
        patch["name"] = name.strip()
    if platform is not None:
        patch["platform"] = platform.strip()
    if parsed_labels is not None:
        patch["labels"] = parsed_labels
    if max_concurrency is not None:
        patch["max_concurrency"] = int(max_concurrency)
    if status is not None:
        patch["status"] = status
    if not patch:
        raise UsageError("至少需要指定 --name/--platform/--label/--clear-labels/--max-concurrency/--status 之一")
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    current = client.get_runner(clean_id)
    ver = int(version) if version is not None else int(current.get("version") or 0)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "runner_id": clean_id,
                "version": ver,
                "current": {k: current.get(k) for k in
                            ("id", "name", "platform", "labels", "max_concurrency", "status", "version")},
                "patch": patch,
            },
            text=f"预览更新 Runner: {current.get('name') or clean_id} (version={ver}, patch={patch})",
        )
    updated = client.update_runner(clean_id, version=ver, name=patch.get("name"),
                                   platform=patch.get("platform"), labels=patch.get("labels"),
                                   max_concurrency=patch.get("max_concurrency"), status=patch.get("status"))
    local_updated = False
    path = hc.hub_runner_config_path(cfg)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and str(raw.get("runner_id") or "") == clean_id:
                for key in ("name", "platform", "labels"):
                    if key in updated:
                        raw[key] = updated[key] if key != "labels" else dict(updated.get("labels") or {})
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tmp.replace(path)
                local_updated = True
        except (OSError, ValueError):
            local_updated = False
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "runner": {k: v for k, v in updated.items() if k != "access_token"},
            "local_runner_config_updated": local_updated,
        },
        text=f"已更新 Runner: {updated.get('name')} (version={updated.get('version')}, "
             f"platform={updated.get('platform') or '-'}, labels={updated.get('labels') or {}})",
    )


def hub_runner_restore(
    cfg: RuntimeConfig,
    runner_id: str,
    *,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Restore a disabled Runner to ready."""
    clean_id = str(runner_id or "").strip()
    if not clean_id:
        raise UsageError("Runner ID 不能为空")
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    current = client.get_runner(clean_id)
    ver = int(version) if version is not None else int(current.get("version") or 0)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "runner_id": clean_id,
                "version": ver,
                "current_status": current.get("status"),
            },
            text=f"预览恢复 Runner: {current.get('name') or clean_id} status={current.get('status')}",
        )
    restored = client.restore_runner(clean_id, version=ver)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "runner": {k: v for k, v in restored.items() if k != "access_token"},
        },
        text=f"已恢复 Runner: {restored.get('name')} status={restored.get('status')} "
             f"(version={restored.get('version')})",
    )


def hub_runner_delete(
    cfg: RuntimeConfig,
    runner_id: str,
    *,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Permanently remove a disabled Runner (server rejects active attempts)."""
    clean_id = str(runner_id or "").strip()
    if not clean_id:
        raise UsageError("Runner ID 不能为空")
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    current = client.get_runner(clean_id)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "runner_id": clean_id,
                "current": {k: current.get(k) for k in
                            ("id", "name", "platform", "labels", "status", "version")},
                "requires_disabled": current.get("status") != "disabled",
                "note": "服务端要求先停用 Runner 且无运行中任务才能永久删除",
            },
            text=f"预览永久删除 Runner: {current.get('name') or clean_id} status={current.get('status')}",
        )
    if current.get("status") != "disabled":
        raise UsageError("请先将 Runner 状态设为 disabled（hub runner-update <id> --status disabled --apply），再永久删除")
    client.purge_runner(clean_id)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "runner_id": clean_id,
            "deleted": True,
        },
        text=f"已永久删除 Runner: {current.get('name') or clean_id} ({clean_id})",
    )


def hub_runner_run(
    cfg: RuntimeConfig,
    *,
    server: str | None = None,
    runner_token: str | None = None,
    once: bool = False,
    poll_seconds: float = 2.0,
    heartbeat_seconds: float = 15.0,
    max_jobs: int | None = None,
    keep_workspace: bool = False,
    default_instance: str = "main",
) -> CommandResult:
    """Run Option A Windows/cross-platform Hub Runner (`--once` or continuous loop)."""
    data = hr.run_loop(
        cfg,
        server=server,
        runner_token=runner_token,
        once=once,
        poll_seconds=poll_seconds,
        heartbeat_seconds=heartbeat_seconds,
        max_jobs=max_jobs,
        keep_workspace=keep_workspace,
        default_instance=default_instance,
    )
    if once:
        if data.get("claimed"):
            ok = data.get("state") == "succeeded"
            return CommandResult(
                data=data,
                text=f"Runner 执行完成: job={data.get('job_id')} state={data.get('state')}",
                returncode=0 if ok else 1,
                phase="ok" if ok else "check",
                error=None if ok else (data.get("error_message") or f"Job 终态为 {data.get('state')}"),
            )
        return CommandResult(data=data, text="Runner 轮询空闲（无匹配排队任务）")

    return CommandResult(
        data=data,
        text=f"Runner 已退出: polls={data.get('polls')} executed={data.get('executed_count')}",
    )


def hub_deploy(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    commit_oid: str | None = None,
    pipeline_path: str = hb.DEPLOY_PIPELINE_PATH,
    wait: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Trigger a remote field deploy Job on Hub (`--apply` to enqueue, optional `--wait`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    data = hb.launch_and_track_job(
        client,
        repo,
        project_hub=proj_ref,
        ref=ref,
        commit_oid=commit_oid,
        pipeline_path=pipeline_path,
        wait=wait,
        poll_interval=poll_seconds,
        timeout_seconds=timeout_seconds,
        download_dir=download_artifacts,
        apply=apply,
    )
    if not apply:
        return CommandResult(
            data=data,
            text=f"预览触发远程部署 Job: {data['repository']['slug']}@{data['commit_oid'][:10]} ({pipeline_path})",
        )
    job = data.get("job") or {}
    state = str(job.get("state") or "")
    failed = wait and state not in ("succeeded",)
    return CommandResult(
        data=data,
        text=f"远程部署 Job: id={job.get('id')} state={state} artifacts={data.get('artifacts_count', 0)}",
        returncode=1 if failed else 0,
        phase="check" if failed else "ok",
        error=(job.get("error_message") or f"部署任务未成功: state={state}") if failed else None,
    )


def hub_remote_diagnose(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    ref: str | None = None,
    commit_oid: str | None = None,
    pipeline_path: str = hb.DIAGNOSE_PIPELINE_PATH,
    wait: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Trigger a remote field diagnostic Job on Hub (`--apply` to enqueue, optional `--wait`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    data = hb.launch_and_track_job(
        client,
        repo,
        project_hub=proj_ref,
        ref=ref,
        commit_oid=commit_oid,
        pipeline_path=pipeline_path,
        wait=wait,
        poll_interval=poll_seconds,
        timeout_seconds=timeout_seconds,
        download_dir=download_artifacts,
        apply=apply,
    )
    if not apply:
        return CommandResult(
            data=data,
            text=f"预览触发远程诊断 Job: {data['repository']['slug']}@{data['commit_oid'][:10]} ({pipeline_path})",
        )
    job = data.get("job") or {}
    state = str(job.get("state") or "")
    failed = wait and state not in ("succeeded",)
    return CommandResult(
        data=data,
        text=f"远程诊断 Job: id={job.get('id')} state={state} artifacts={data.get('artifacts_count', 0)}",
        returncode=1 if failed else 0,
        phase="check" if failed else "ok",
        error=(job.get("error_message") or f"诊断任务未成功: state={state}") if failed else None,
    )


def hub_jobs(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List Hub Jobs for a repository."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
    items = client.list_jobs(str(repo_obj["id"]))
    lines = [
        f"{j.get('id')}  [{j.get('state', '-'):9s}] {j.get('pipeline_path')} commit={str(j.get('commit_oid') or '')[:10]}"
        for j in items
    ]
    return CommandResult(
        data={"repository": {"id": repo_obj["id"], "slug": repo_obj.get("slug")}, "count": len(items), "jobs": items},
        text="\n".join(lines) or "(无 Job 记录)",
    )


def hub_job(
    cfg: RuntimeConfig,
    job_id: str,
    *,
    wait: bool = False,
    logs: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Inspect or wait on a Hub Job, fetching logs and optionally downloading artifacts."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    if wait:
        data = hb.wait_for_job(
            client,
            job_id,
            poll_interval=poll_seconds,
            timeout_seconds=timeout_seconds,
            download_dir=download_artifacts,
        )
    else:
        job = client.get_job(job_id)
        log_rows = client.get_all_job_logs(job_id) if logs else []
        artifacts = client.list_job_artifacts(job_id)
        downloaded: list[dict[str, Any]] = []
        if download_artifacts and artifacts:
            data_wait = hb.wait_for_job(
                client,
                job_id,
                poll_interval=0.1,
                timeout_seconds=0.1,
                download_dir=download_artifacts,
            )
            downloaded = data_wait["downloaded_artifacts"]
            if not log_rows:
                log_rows = data_wait["logs"]
        data = {
            "job": job,
            "timed_out": False,
            "logs_count": len(log_rows),
            "logs": log_rows,
            "artifacts_count": len(artifacts),
            "artifacts": artifacts,
            "downloaded_artifacts": downloaded,
        }
    job_obj = data["job"]
    return CommandResult(
        data=data,
        text=f"Job {job_obj.get('id')}: state={job_obj.get('state')} logs={data.get('logs_count')} artifacts={data.get('artifacts_count')}",
    )


def hub_job_cancel(
    cfg: RuntimeConfig,
    job_id: str,
    *,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Preview or request cancellation of a Hub Job."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    if not apply:
        job = client.get_job(job_id)
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "job": job,
            },
            text=f"预览取消 Job: {job_id} (current_state={job.get('state')})",
        )
    job = client.cancel_job(job_id)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "job": job,
        },
        text=f"已请求取消 Job: {job_id} (cancel_requested={job.get('cancel_requested')})",
    )


def hub_field_diagnose(
    cfg: RuntimeConfig,
    project: str,
    *,
    out_dir: str = "diag_report",
    live: bool = False,
    with_collage: bool = True,
    with_baseline: bool = True,
) -> CommandResult:
    """Collect local diagnostics, buffer NG collage, and baseline summary into `out_dir`."""
    data = hb.collect_field_diagnose_report(
        cfg,
        project,
        out_dir=out_dir,
        live=live,
        with_collage=with_collage,
        with_baseline=with_baseline,
    )
    ok = bool(data.get("diagnose_ok"))
    return CommandResult(
        data=data,
        text=f"已生成现场诊断报告: {data['report_path']} (diagnose_ok={ok})",
        returncode=0 if ok else 1,
        phase="ok" if ok else "check",
        error=None if ok else "现场静态或运行态诊断存在异常，请查看 diagnose_report.json",
    )


def hub_field_deploy(
    cfg: RuntimeConfig,
    *,
    bundle_dir: str = "project",
    as_name: str | None = None,
    out_dir: str = "deploy_report",
    overwrite: bool = True,
    with_deps: bool = True,
    apply: bool = False,
) -> CommandResult:
    """Import a workspace share bundle locally on a field machine, validate, and emit deploy report."""
    data = hb.execute_field_deploy(
        cfg,
        bundle_dir=bundle_dir,
        as_name=as_name,
        out_dir=out_dir,
        overwrite=overwrite,
        with_deps=with_deps,
        apply=apply,
    )
    verb = "已完成现场部署校验" if data.get("applied") else "预览现场部署"
    ok = True if not data.get("applied") else bool(data.get("validation_ok") and data.get("resources_ready"))
    return CommandResult(
        data=data,
        text=f"{verb}: {data.get('project')}",
        returncode=0 if ok else 4,
        phase="ok" if ok else "validation",
        error=None if ok else "现场部署后工程结构或资源校验未就绪",
    )


def hub_release_publish(
    cfg: RuntimeConfig,
    repo: str,
    *,
    build_job_id: str,
    version_label: str,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Create an immutable Release snapshot from a succeeded build Job (preview unless `--apply`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
    repo_id = str(repo_obj["id"])
    clean_label = str(version_label or "").strip()
    if not clean_label:
        raise UsageError("--version-label 不能为空")

    if not apply:
        job = client.get_job(build_job_id)
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
                "build_job_id": build_job_id,
                "build_job_state": job.get("state"),
                "version_label": clean_label,
            },
            text=f"预览发布 Release: {repo_obj.get('slug')}@{clean_label} (job={build_job_id}, state={job.get('state')})",
        )

    rel = client.create_release(repo_id, build_job_id=build_job_id, version_label=clean_label)
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "repository": {"id": repo_id, "slug": repo_obj.get("slug")},
            "release": rel,
        },
        text=f"已发布 Release: {rel.get('version_label')} (id={rel.get('id')}, artifacts={len(rel.get('artifacts') or [])})",
    )


def hub_releases(
    cfg: RuntimeConfig,
    repo: str,
    *,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List immutable Releases for a Hub repository."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    repo_obj = client.resolve_repository(repo, project_ref=proj_ref)
    items = client.list_releases(str(repo_obj["id"]))
    lines = [
        f"{r.get('version_label', '-'):18s} [{r.get('state', '-')}] {r.get('id')}  commit={str(r.get('commit_oid') or '')[:10]}"
        for r in items
    ]
    return CommandResult(
        data={"repository": {"id": repo_obj["id"], "slug": repo_obj.get("slug")}, "count": len(items), "releases": items},
        text="\n".join(lines) or "(无 Release 记录)",
    )


def hub_env_create(
    cfg: RuntimeConfig,
    slug: str,
    *,
    name: str,
    project_hub: str | None = None,
    description: str = "",
    platform: str = "",
    labels: Sequence[str] | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Create a deployment Environment binding `target_platform`/`target_labels` (human `project.manage`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    if not proj_ref:
        raise UsageError("请指定 --project-hub 或在 hub auth 中配置默认工程")
    proj_obj = client.resolve_project(proj_ref)
    parsed_labels = _parse_kv_pairs(labels, flag="--label")

    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "project": {"id": proj_obj["id"], "slug": proj_obj.get("slug")},
                "slug": slug,
                "name": name,
                "description": description,
                "target_platform": platform.strip(),
                "target_labels": parsed_labels,
            },
            text=f"预览创建环境: {proj_obj.get('slug')}/{slug} (platform={platform or '-'}, labels={parsed_labels})",
        )

    env = client.create_environment(
        str(proj_obj["id"]),
        slug=slug,
        name=name,
        description=description,
        target_platform=platform.strip(),
        target_labels=parsed_labels,
    )
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "environment": env,
        },
        text=f"已创建环境: {env.get('slug')} (id={env.get('id')})",
    )


def hub_envs(
    cfg: RuntimeConfig,
    *,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List deployment Environments for a Hub project (or across accessible projects)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    envs: list[dict[str, Any]] = []
    if proj_ref:
        proj = client.resolve_project(proj_ref)
        for e in client.list_environments(str(proj["id"])):
            envs.append({**e, "project_slug": proj.get("slug")})
    else:
        for proj in client.list_projects():
            for e in client.list_environments(str(proj["id"])):
                envs.append({**e, "project_slug": proj.get("slug")})
    lines = [
        f"{(e.get('project_slug') or '-')}/{e.get('slug', '-'):18s} [{e.get('state', '-')}] "
        f"plat={e.get('target_platform') or '-':12s} cur={e.get('current_release_id') or '-'}"
        for e in envs
    ]
    return CommandResult(
        data={"count": len(envs), "environments": envs},
        text="\n".join(lines) or "(无环境配置)",
    )


def hub_env_update(
    cfg: RuntimeConfig,
    env_ref: str,
    *,
    project_hub: str | None = None,
    name: str | None = None,
    description: str | None = None,
    platform: str | None = None,
    labels: Sequence[str] | None = None,
    state: str | None = None,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Update an Environment with `If-Match` CAS (preview unless `--apply`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    env_obj = client.resolve_environment(env_ref, project_ref=proj_ref)
    parsed_labels = _parse_kv_pairs(labels, flag="--label") if labels is not None else None
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "environment": env_obj,
                "patch": {
                    k: v
                    for k, v in {
                        "name": name,
                        "description": description,
                        "target_platform": platform,
                        "target_labels": parsed_labels,
                        "state": state,
                    }.items()
                    if v is not None
                },
            },
            text=f"预览更新环境: {env_obj.get('slug')} (version={env_obj.get('version')})",
        )
    updated = client.update_environment(
        str(env_obj["id"]),
        version=version if version is not None else int(env_obj["version"]),
        name=name,
        description=description,
        target_platform=platform,
        target_labels=parsed_labels,
        state=state,
    )
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "environment": updated,
        },
        text=f"已更新环境: {updated.get('slug')} (version={updated.get('version')}, state={updated.get('state')})",
    )


def hub_env_delete(
    cfg: RuntimeConfig,
    env_ref: str,
    *,
    project_hub: str | None = None,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Delete an Environment with `If-Match` CAS (preview unless `--apply`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    env_obj = client.resolve_environment(env_ref, project_ref=proj_ref)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "environment": env_obj,
            },
            text=f"预览删除环境: {env_obj.get('slug')} (id={env_obj.get('id')})",
        )
    client.delete_environment(
        str(env_obj["id"]),
        version=version if version is not None else int(env_obj["version"]),
    )
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "deleted_id": env_obj["id"],
            "slug": env_obj.get("slug"),
        },
        text=f"已删除环境: {env_obj.get('slug')}",
    )


def hub_ssh(
    cfg: RuntimeConfig,
    environment: str,
    *,
    ttl: int = 600,
    user: str | None = None,
    port: int | None = None,
    print_command: bool = False,
    dry_run: bool = False,
    identity: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Open a short-lived SSH session to a Hub Environment with a signed certificate.

    Default behaviour executes native ``ssh`` with the terminal inherited.  Both
    ``--print`` and ``--dry-run`` skip execution; ``--print`` emits the equivalent
    command while ``--dry-run`` reports the plan plus the real certificate
    metadata returned by the Hub grant endpoint.  All temporary key/certificate
    material is removed on every path.
    """
    if int(ttl) <= 0:
        raise UsageError("--ttl 必须是正整数秒")
    if port is not None and not (1 <= int(port) <= 65535):
        raise UsageError("--port 必须在 1..65535 之间")

    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    target = hssh.resolve_target(client, environment, user=user, port=port)
    relay_info: dict[str, Any] | None = None
    if target.environment and target.use_certificate and client.token:
        try:
            relay_info = ssh_relay.relay_status(
                client.server_url, client.token, str(target.environment_id or ""), timeout=5.0
            )
        except Exception as exc:
            relay_info = {"available": False, "message": str(exc)}
    use_relay = bool(relay_info and relay_info.get("available"))

    env_summary: dict[str, Any] | None = None
    if target.environment:
        env_summary = {
            key: target.environment.get(key)
            for key in ("id", "slug", "name", "project_id", "target_platform")
            if target.environment.get(key) is not None
        }
    config_summary: dict[str, Any] | None = None
    if target.ssh_config:
        config_summary = {
            key: target.ssh_config.get(key)
            for key in (
                "environment_id",
                "enabled",
                "host",
                "port",
                "username",
                "version",
                "created_at",
                "updated_at",
            )
            if target.ssh_config.get(key) is not None
        }

    # --dry-run / --print are side-effect free: no key generation and no
    # POST /ssh/certificates (which would consume a serial and create audit
    # records).  They only show the planned GET-derived endpoint and a
    # placeholder command template.
    if dry_run or print_command:
        planned_command = hssh.plan_ssh_command(
            with_certificate=target.use_certificate,
            port=target.port,
            user=target.user,
            host=target.host,
        )
        command_text = hssh.format_command(planned_command)
        data: dict[str, Any] = {
            "environment_ref": environment,
            "environment": env_summary,
            "environment_config": config_summary,
            "ssh_identifier": target.identifier,
            "resolution": target.resolution,
            "resolution_error": target.resolution_error,
            "host": target.host,
            "port": target.port,
            "user": target.user,
            "requested_user": target.requested_user,
            "ttl_seconds": int(ttl),
            "identity_source": None,
            "identity_path": None,
            "certificate_issued": False,
            "certificate": None,
            "connection_mode": "relay" if use_relay else "direct",
            "relay": relay_info if use_relay else (relay_info or None),
            "ssh_command": list(planned_command),
            "ssh_command_text": command_text,
            "executed": False,
            "print_only": bool(print_command),
            "dry_run": bool(dry_run),
            "planned": True,
        }
        if dry_run:
            if target.use_certificate:
                cert_line = "证书: 执行时才申请短期证书（dry-run 不调用 /ssh/certificates）"
            else:
                cert_line = "证书: 不适用（host_fallback 无环境 SSH 配置）"
            relay_line = (
                f"中继: Hub -> Runner {relay_info.get('runner_name') or relay_info.get('runner_id')} "
                f"({relay_info.get('runner_id')})"
                if use_relay else
                (f"中继不可用: {relay_info.get('message')}" if relay_info else "中继: 未检测")
            )
            text = "\n".join([
                f"Hub SSH 计划 ({target.resolution}): {target.user}@{target.host}:{target.port} ttl={int(ttl)}s",
                cert_line,
                relay_line,
                f"命令模板: {command_text}",
            ])
            return CommandResult(data=data, text=text)
        return CommandResult(data=data, text=command_text)

    temp_dir = hssh.make_temp_dir()
    bridge = None
    try:
        if use_relay:
            bridge = ssh_relay.SessionBridge(
                client.server_url, client.token or "", str(target.environment_id or ""),
                runner_id=str(relay_info.get("runner_id") or "") or None,
            )
            try:
                relay_port = bridge.start()
            except ssh_relay.RelayUnavailable as exc:
                raise RuntimeFailure(
                    f"Hub SSH 中继不可用: {exc}", code="HUB_SSH_NOT_CONFIGURED", source="hub",
                    retryable=False, details={"relay": relay_info, "message": str(exc)},
                ) from exc
            prepared = hssh.prepare_session(
                client, target, temp_dir=temp_dir, ttl_seconds=int(ttl), identity=identity,
                connect_host="127.0.0.1", connect_port=relay_port,
            )
        else:
            prepared = hssh.prepare_session(
                client,
                target,
                temp_dir=temp_dir,
                ttl_seconds=int(ttl),
                identity=identity,
            )
        command_text = hssh.format_command(prepared.command)
        response = prepared.certificate_response
        certificate_meta: dict[str, Any] | None = None
        if response is not None:
            certificate_meta = {
                "path": str(prepared.certificate) if prepared.certificate else None,
                "id": response.get("id"),
                "environment_id": response.get("environment_id"),
                "serial": response.get("serial"),
                "key_id": response.get("key_id"),
                "principal": response.get("principal"),
                "public_key_fingerprint": response.get("public_key_fingerprint"),
                "ca_public_key": response.get("ca_public_key"),
                "valid_after": response.get("valid_after"),
                "valid_before": response.get("valid_before"),
                "expires_at": response.get("expires_at"),
                "created_at": response.get("created_at"),
            }
        data = {
            "environment_ref": environment,
            "environment": env_summary,
            "environment_config": config_summary,
            "ssh_identifier": target.identifier,
            "resolution": target.resolution,
            "resolution_error": target.resolution_error,
            "host": prepared.host,
            "port": prepared.port,
            "user": prepared.user,
            "requested_user": target.requested_user,
            "ttl_seconds": int(ttl),
            "identity_source": prepared.identity_source,
            "identity_path": str(prepared.private_key),
            "certificate_issued": response is not None,
            "certificate": certificate_meta,
            "connection_mode": "relay" if use_relay else "direct",
            "relay": relay_info if use_relay else (relay_info or None),
            "ssh_command": list(prepared.command),
            "ssh_command_text": command_text,
            "executed": False,
            "print_only": bool(print_command),
            "dry_run": bool(dry_run),
            "planned": False,
        }
        if response is not None:
            for key in ("serial", "valid_after", "valid_before", "expires_at"):
                if response.get(key) is not None:
                    data[key] = response.get(key)

        exit_code = hssh.execute_ssh(prepared.command)
        data["executed"] = True
        data["exit_code"] = exit_code
        return CommandResult(
            data=data,
            text=f"SSH 会话结束: {prepared.user}@{prepared.host}:{prepared.port} "
                 f"{'(via Hub relay)' if use_relay else ''} (exit={exit_code})",
        )
    finally:
        if bridge is not None:
            bridge.close()
        hssh.cleanup_temp_dir(temp_dir)


def hub_release_deploy(
    cfg: RuntimeConfig,
    env_ref: str,
    *,
    release_id: str,
    project_hub: str | None = None,
    wait: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Deploy an immutable Release to a Hub Environment (`.hub/deploy.json` + `health_check`)."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    env_obj = client.resolve_environment(env_ref, project_ref=proj_ref)
    rel_obj = client.get_release(release_id)

    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "environment": env_obj,
                "release": rel_obj,
            },
            text=f"预览发布部署: {rel_obj.get('version_label')} -> {env_obj.get('slug')}",
        )

    dep = client.create_deployment(str(env_obj["id"]), release_id=str(rel_obj["id"]))
    if not wait:
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_hub",
                "persisted_to_hub": True,
                "environment": env_obj,
                "deployment": dep,
            },
            text=f"已创建部署: id={dep.get('id')} state={dep.get('state')} job={dep.get('job_id')}",
        )

    tracked = hb.wait_for_deployment(
        client,
        str(dep["id"]),
        poll_interval=poll_seconds,
        timeout_seconds=timeout_seconds,
        download_dir=download_artifacts,
    )
    final_dep = tracked["deployment"]
    st = str(final_dep.get("state") or "")
    failed = st != "succeeded"
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "environment": env_obj,
            **tracked,
        },
        text=f"部署完成: id={final_dep.get('id')} state={st} error={final_dep.get('error_code') or '-'}",
        returncode=1 if failed else 0,
        phase="check" if failed else "ok",
        error=(final_dep.get("error_message") or f"部署状态为 {st}") if failed else None,
    )


def hub_release_rollout(
    cfg: RuntimeConfig,
    release_id: str,
    *,
    env_refs: Sequence[str] | None = None,
    project_hub: str | None = None,
    platform: str | None = None,
    labels: Sequence[str] | None = None,
    wait: bool = False,
    poll_seconds: float = 1.0,
    wait_timeout_seconds: float = 300.0,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Fan out one immutable Release to every matching Hub Environment.

    Preview by default. With ``apply=True`` this creates one Deployment per
    matching Environment; each field Runner that is online and matches the
    environment's platform/labels claims its Deployment separately.
    """
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    release = client.get_release(release_id)
    repo_id = str(release.get("repository_id") or "")
    repo_obj: dict[str, Any] | None = None
    if repo_id:
        try:
            repo_obj = client.get_repository(repo_id)
        except CliError:
            repo_obj = None
    project_id = str((repo_obj or {}).get("project_id") or "")
    if not project_id:
        proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
        if proj_ref:
            project_id = str(client.resolve_project(proj_ref)["id"])
    if not project_id:
        raise UsageError("无法从 Release 解析所属 Hub 工程；请传 --project-hub")

    wanted = {str(item).strip() for item in (env_refs or ()) if str(item).strip()}
    required_labels = _parse_kv_pairs(labels, flag="--label")
    selected: list[dict[str, Any]] = []
    all_envs = client.list_environments(project_id)
    for env in all_envs:
        refs = {
            str(env.get("id") or ""),
            str(env.get("slug") or ""),
            str(env.get("name") or ""),
        }
        if wanted and not (refs & wanted):
            continue
        if platform and str(env.get("target_platform") or "") != str(platform):
            continue
        env_labels = env.get("target_labels") or {}
        if isinstance(env_labels, str):
            try:
                env_labels = json.loads(env_labels)
            except ValueError:
                env_labels = {}
        if not isinstance(env_labels, dict):
            env_labels = {}
        if any(str(env_labels.get(key)) != str(value) for key, value in required_labels.items()):
            continue
        selected.append(env)

    def summary(env: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": env.get("id"),
            "slug": env.get("slug"),
            "name": env.get("name"),
            "target_platform": env.get("target_platform"),
            "target_labels": env.get("target_labels"),
            "current_release_id": env.get("current_release_id"),
        }

    release_summary = {
        key: release.get(key)
        for key in ("id", "version_label", "repository_id", "build_job_id", "state", "created_at")
        if release.get(key) is not None
    }

    if not apply:
        rows = [
            {"environment": summary(env), "deployment": None, "planned": True}
            for env in selected
        ]
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "release": release_summary,
                "matched": len(selected),
                "total_environments": len(all_envs),
                "results": rows,
            },
            text=(
                f"预览统一更新: {release.get('version_label') or release_id} -> "
                f"{len(selected)}/{len(all_envs)} 个环境（加 --apply 入队）"
            ),
        )

    rows: list[dict[str, Any]] = []
    failed = 0
    for env in selected:
        row: dict[str, Any] = {"environment": summary(env)}
        try:
            deployment = client.create_deployment(str(env["id"]), release_id=str(release["id"]))
            row["deployment"] = deployment
            if wait:
                tracked = hb.wait_for_deployment(
                    client,
                    str(deployment["id"]),
                    poll_interval=poll_seconds,
                    timeout_seconds=wait_timeout_seconds,
                )
                row["deployment"] = tracked.get("deployment")
                row["logs"] = tracked.get("logs")
                row["artifacts"] = tracked.get("artifacts")
                state = str((tracked.get("deployment") or {}).get("state") or "")
                if state != "succeeded":
                    failed += 1
        except CliError as exc:
            failed += 1
            row["error"] = str(exc)
            row["code"] = exc.code
        rows.append(row)

    if not selected:
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_hub",
                "persisted_to_hub": True,
                "release": release_summary,
                "matched": 0,
                "total_environments": len(all_envs),
                "results": rows,
                "failed": 0,
            },
            text="没有匹配的 Hub 环境；未创建任何部署",
            returncode=1,
            phase="check",
            error="没有匹配的 Hub 环境",
        )

    returncode = 1 if failed else 0
    return CommandResult(
        data={
            "applied": True,
            "effect_tier": "applied_to_hub",
            "persisted_to_hub": True,
            "release": release_summary,
            "matched": len(selected),
            "total_environments": len(all_envs),
            "results": rows,
            "failed": failed,
            "wait": bool(wait),
        },
        text=(
            f"已创建 {len(selected)} 个部署: {release.get('version_label') or release_id} "
            f"(failed={failed})"
        ),
        returncode=returncode,
        phase="check" if failed else "ok",
        error=f"{failed} 个环境部署失败" if failed else None,
    )


def hub_deployments(
    cfg: RuntimeConfig,
    env_ref: str,
    *,
    project_hub: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """List Deployments for a Hub Environment."""
    client, settings = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    proj_ref = project_hub or settings.default_project_id or settings.default_project_slug
    env_obj = client.resolve_environment(env_ref, project_ref=proj_ref)
    items = client.list_deployments(str(env_obj["id"]))
    lines = [
        f"{d.get('id')}  [{d.get('action', '-'):8s}] [{d.get('state', '-'):11s}] release={d.get('release_id')}"
        for d in items
    ]
    return CommandResult(
        data={"environment": {"id": env_obj["id"], "slug": env_obj.get("slug")}, "count": len(items), "deployments": items},
        text="\n".join(lines) or "(无部署记录)",
    )


def hub_deployment(
    cfg: RuntimeConfig,
    deployment_id: str,
    *,
    wait: bool = False,
    logs: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> CommandResult:
    """Inspect or wait on a Hub Deployment, optionally fetching underlying Job logs & artifacts."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    if wait:
        data = hb.wait_for_deployment(
            client,
            deployment_id,
            poll_interval=poll_seconds,
            timeout_seconds=timeout_seconds,
            download_dir=download_artifacts,
        )
    else:
        dep = client.get_deployment(deployment_id)
        job_id = str(dep.get("job_id") or "")
        job = client.get_job(job_id) if job_id else None
        log_rows = client.get_all_job_logs(job_id) if (logs and job_id) else []
        artifacts = client.list_job_artifacts(job_id) if job_id else []
        downloaded: list[dict[str, Any]] = []
        if download_artifacts and job_id and artifacts:
            w = hb.wait_for_job(client, job_id, poll_interval=0.1, timeout_seconds=0.1, download_dir=download_artifacts)
            downloaded = w["downloaded_artifacts"]
            if not log_rows:
                log_rows = w["logs"]
        data = {
            "deployment": dep,
            "timed_out": False,
            "job": job,
            "logs_count": len(log_rows),
            "logs": log_rows,
            "artifacts_count": len(artifacts),
            "artifacts": artifacts,
            "downloaded_artifacts": downloaded,
        }
    d = data["deployment"]
    return CommandResult(
        data=data,
        text=f"Deployment {d.get('id')}: action={d.get('action')} state={d.get('state')} job={d.get('job_id')}",
    )


def hub_deployment_rollback(
    cfg: RuntimeConfig,
    deployment_id: str,
    *,
    version: int | None = None,
    wait: bool = False,
    poll_seconds: float = 1.0,
    timeout_seconds: float = 300.0,
    download_artifacts: str | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Create a rollback Deployment from a succeeded Deployment (preview unless `--apply`)."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    cur = client.get_deployment(deployment_id)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "source_deployment": cur,
                "target_previous_release_id": cur.get("previous_release_id"),
            },
            text=f"预览回滚部署: {deployment_id} -> release {cur.get('previous_release_id')}",
        )

    rb = client.rollback_deployment(
        deployment_id,
        version=version if version is not None else int(cur["version"]),
    )
    if not wait:
        return CommandResult(
            data={
                "applied": True,
                "effect_tier": "applied_to_hub",
                "persisted_to_hub": True,
                "deployment": rb,
            },
            text=f"已触发回滚部署: id={rb.get('id')} state={rb.get('state')} release={rb.get('release_id')}",
        )

    tracked = hb.wait_for_deployment(
        client,
        str(rb["id"]),
        poll_interval=poll_seconds,
        timeout_seconds=timeout_seconds,
        download_dir=download_artifacts,
    )
    st = str(tracked["deployment"].get("state") or "")
    failed = st != "succeeded"
    return CommandResult(
        data={"applied": True, "effect_tier": "applied_to_hub", "persisted_to_hub": True, **tracked},
        text=f"回滚部署完成: id={tracked['deployment'].get('id')} state={st}",
        returncode=1 if failed else 0,
        phase="check" if failed else "ok",
        error=(tracked["deployment"].get("error_message") or f"回滚状态为 {st}") if failed else None,
    )


def hub_deployment_cancel(
    cfg: RuntimeConfig,
    deployment_id: str,
    *,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Cancel a queued or running Deployment (preview unless `--apply`)."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    cur = client.get_deployment(deployment_id)
    if not apply:
        return CommandResult(
            data={"applied": False, "effect_tier": "previewed", "persisted_to_hub": False, "deployment": cur},
            text=f"预览取消部署: {deployment_id} (state={cur.get('state')})",
        )
    res = client.cancel_deployment(
        deployment_id,
        version=version if version is not None else int(cur["version"]),
    )
    return CommandResult(
        data={"applied": True, "effect_tier": "applied_to_hub", "persisted_to_hub": True, "deployment": res},
        text=f"已请求取消部署: {res.get('id')} (state={res.get('state')})",
    )


def hub_deployment_reconcile(
    cfg: RuntimeConfig,
    deployment_id: str,
    *,
    observed: str,
    release_id: str | None = None,
    version: int | None = None,
    server: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
    apply: bool = False,
) -> CommandResult:
    """Reconcile an `unknown` Deployment after operator inspection (preview unless `--apply`)."""
    client, _ = _client_from_args(cfg, server=server, token=token, timeout=timeout)
    cur = client.get_deployment(deployment_id)
    if not apply:
        return CommandResult(
            data={
                "applied": False,
                "effect_tier": "previewed",
                "persisted_to_hub": False,
                "deployment": cur,
                "observed": observed,
                "release_id": release_id,
            },
            text=f"预览对账部署: {deployment_id} -> observed={observed}",
        )
    res = client.reconcile_deployment(
        deployment_id,
        observed=observed,
        release_id=release_id,
        version=version if version is not None else int(cur["version"]),
    )
    return CommandResult(
        data={"applied": True, "effect_tier": "applied_to_hub", "persisted_to_hub": True, "deployment": res},
        text=f"已完成部署对账: {res.get('id')} (state={res.get('state')})",
    )
