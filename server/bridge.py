"""Modular HTTP bridge backing the AutoVision Server Control Center.

Designed with a route-registry pattern so Hub management, edge IPC telemetry,
algorithm/project lab, and daemon control modules can be mounted independently.
"""

from __future__ import annotations

import json
import mimetypes
import secrets
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

from vision_cli import hub_client as hc

from vision_cli.config import ASSET_ROOT, RuntimeConfig
from vision_cli.domains import hub as hub_dom
from vision_cli.domains import project as proj_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import CliError

RouteHandler = Callable[[dict[str, Any], dict[str, list[str]]], tuple[int, dict[str, Any]]]


def default_static_dir() -> Path:
    """Resolve packaged or repo-local `server/dist` directory."""
    candidates = [
        Path(ASSET_ROOT) / "server" / "dist",
        Path(__file__).resolve().parent / "dist",
    ]
    for c in candidates:
        if (c / "index.html").is_file():
            return c
    return candidates[-1]


def _envelope_ok(op: str, res: CommandResult) -> tuple[int, dict[str, Any]]:
    status = 200 if res.returncode == 0 else 400
    return status, {
        "ok": res.returncode == 0,
        "returncode": res.returncode,
        "operation": op,
        "phase": res.phase,
        "data": res.data,
        "text": res.text,
        "error": res.error,
    }


def _envelope_err(op: str, exc: Exception) -> tuple[int, dict[str, Any]]:
    if isinstance(exc, CliError):
        return 400, {
            "ok": False,
            "returncode": int(exc.returncode),
            "operation": op,
            "phase": exc.phase,
            "data": dict(getattr(exc, "details", None) or {}),
            "text": "",
            "error": str(exc),
        }
    return 500, {
        "ok": False,
        "returncode": 1,
        "operation": op,
        "phase": "error",
        "data": {},
        "text": "",
        "error": f"{type(exc).__name__}: {exc}",
    }


def _q1(qs: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    vals = qs.get(key)
    if not vals:
        return default
    v = str(vals[0]).strip()
    return v if v else default


def _str_opt(body: dict[str, Any], key: str) -> str | None:
    v = body.get(key)
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _list_opt(body: dict[str, Any], key: str) -> list[str] | None:
    v = body.get(key)
    if v is None:
        return None
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return None


class ServerBridgeState:
    """Thread-safe shared state & extensible route registry for Server UI."""

    def __init__(
        self,
        cfg: RuntimeConfig | None = None,
        *,
        static_dir: Path | None = None,
        token: str | None = None,
    ) -> None:
        self.cfg = cfg or RuntimeConfig.load()
        self.static_dir = (static_dir or default_static_dir()).resolve()
        self.token = token or secrets.token_urlsafe(32)
        self._lock = threading.RLock()
        self._routes: dict[tuple[str, str], RouteHandler] = {}
        register_core_routes(self)
        register_hub_routes(self)

    def route(self, method: str, path: str, handler: RouteHandler) -> None:
        self._routes[(method.upper(), path)] = handler

    def dispatch(self, method: str, path: str, body: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]] | None:
        handler = self._routes.get((method.upper(), path))
        if handler is None:
            return None
        return handler(body, qs)


def register_core_routes(state: ServerBridgeState) -> None:
    """Core health, module capabilities, and workspace path settings."""

    def health(_body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return 200, {
            "ok": True,
            "data": {
                "service": "autovision-server",
                "modules": ["hub"],
                "reserved_modules": ["edge-ipc", "project-lab", "field-ops"],
            },
        }

    def settings_get(_body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return 200, {
            "ok": True,
            "data": {
                "bin_dir": str(state.cfg.bin_dir),
                "project_dir": str(state.cfg.project_dir),
                "state_dir": str(state.cfg.state_dir),
            },
        }

    def settings_update(body: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        with state._lock:
            cur = state.cfg
            state.cfg = RuntimeConfig.load(
                bin_dir=_str_opt(body, "bin_dir") or cur.bin_dir,
                project_dir=_str_opt(body, "project_dir") or cur.project_dir,
                state_dir=_str_opt(body, "state_dir") or cur.state_dir,
            )
            return 200, {
                "ok": True,
                "data": {
                    "bin_dir": str(state.cfg.bin_dir),
                    "project_dir": str(state.cfg.project_dir),
                    "state_dir": str(state.cfg.state_dir),
                },
            }

    state.route("GET", "/api/health", health)
    state.route("GET", "/api/settings", settings_get)
    state.route("POST", "/api/settings", settings_update)


def register_hub_routes(state: ServerBridgeState) -> None:
    """Mount all Hub domain capabilities onto the Server bridge."""

    def call_hub(op: str, fn: Callable[[], CommandResult]) -> tuple[int, dict[str, Any]]:
        try:
            return _envelope_ok(op, fn())
        except Exception as exc:
            return _envelope_err(op, exc)

    def hub_status(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        check = _q1(qs, "check") in ("1", "true", "yes")
        return call_hub("hub.status", lambda: hub_dom.hub_status(state.cfg, check=check))

    def hub_auth(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.auth",
            lambda: hub_dom.hub_auth(
                state.cfg,
                server=_str_opt(b, "server"),
                username=_str_opt(b, "username"),
                token=_str_opt(b, "token"),
                default_project=_str_opt(b, "default_project"),
                deps_repo=_str_opt(b, "deps_repo"),
                index_repo=_str_opt(b, "index_repo"),
                clear=bool(b.get("clear", False)),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_projects(_b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub("hub.projects", lambda: hub_dom.hub_projects(state.cfg))

    def hub_repos(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub("hub.repos", lambda: hub_dom.hub_repos(state.cfg, project_hub=_q1(qs, "project_hub")))

    def hub_envs(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub("hub.envs", lambda: hub_dom.hub_envs(state.cfg, project_hub=_q1(qs, "project_hub")))

    def hub_env_create(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.env_create",
            lambda: hub_dom.hub_env_create(
                state.cfg,
                str(b.get("slug") or ""),
                name=str(b.get("name") or ""),
                project_hub=_str_opt(b, "project_hub"),
                description=str(b.get("description") or ""),
                platform=str(b.get("platform") or ""),
                labels=_list_opt(b, "labels"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_env_update(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ver = b.get("version")
        return call_hub(
            "hub.env_update",
            lambda: hub_dom.hub_env_update(
                state.cfg,
                str(b.get("env_ref") or ""),
                project_hub=_str_opt(b, "project_hub"),
                name=_str_opt(b, "name"),
                description=_str_opt(b, "description"),
                platform=_str_opt(b, "platform"),
                labels=_list_opt(b, "labels"),
                state=_str_opt(b, "state"),
                version=int(ver) if ver is not None else None,
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_env_delete(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ver = b.get("version")
        return call_hub(
            "hub.env_delete",
            lambda: hub_dom.hub_env_delete(
                state.cfg,
                str(b.get("env_ref") or ""),
                project_hub=_str_opt(b, "project_hub"),
                version=int(ver) if ver is not None else None,
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_runners(_b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub("hub.runners", lambda: hub_dom.hub_runners(state.cfg))

    def hub_runner_register(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.runner_register",
            lambda: hub_dom.hub_runner_register(
                state.cfg,
                str(b.get("name") or ""),
                platform=str(b.get("platform") or ""),
                labels=_list_opt(b, "labels"),
                save=bool(b.get("save", False)),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_releases(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.releases",
            lambda: hub_dom.hub_releases(state.cfg, str(_q1(qs, "repo") or ""), project_hub=_q1(qs, "project_hub")),
        )

    def hub_release_publish(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.release_publish",
            lambda: hub_dom.hub_release_publish(
                state.cfg,
                str(b.get("repo") or ""),
                build_job_id=str(b.get("build_job_id") or ""),
                version_label=str(b.get("version_label") or ""),
                project_hub=_str_opt(b, "project_hub"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_release_deploy(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.release_deploy",
            lambda: hub_dom.hub_release_deploy(
                state.cfg,
                str(b.get("env_ref") or ""),
                release_id=str(b.get("release_id") or ""),
                project_hub=_str_opt(b, "project_hub"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_release_rollout(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.release_rollout",
            lambda: hub_dom.hub_release_rollout(
                state.cfg,
                str(b.get("release_id") or ""),
                env_refs=_list_opt(b, "env_refs"),
                project_hub=_str_opt(b, "project_hub"),
                platform=_str_opt(b, "platform"),
                labels=_list_opt(b, "labels"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_deployments(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.deployments",
            lambda: hub_dom.hub_deployments(state.cfg, str(_q1(qs, "env_ref") or ""), project_hub=_q1(qs, "project_hub")),
        )

    def hub_deployment(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        logs = _q1(qs, "logs") in ("1", "true", "yes")
        return call_hub("hub.deployment", lambda: hub_dom.hub_deployment(state.cfg, str(_q1(qs, "id") or ""), logs=logs))

    def hub_deployment_rollback(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ver = b.get("version")
        return call_hub(
            "hub.deployment_rollback",
            lambda: hub_dom.hub_deployment_rollback(
                state.cfg,
                str(b.get("deployment_id") or ""),
                version=int(ver) if ver is not None else None,
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_deployment_cancel(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ver = b.get("version")
        return call_hub(
            "hub.deployment_cancel",
            lambda: hub_dom.hub_deployment_cancel(
                state.cfg,
                str(b.get("deployment_id") or ""),
                version=int(ver) if ver is not None else None,
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_deployment_reconcile(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ver = b.get("version")
        return call_hub(
            "hub.deployment_reconcile",
            lambda: hub_dom.hub_deployment_reconcile(
                state.cfg,
                str(b.get("deployment_id") or ""),
                observed=str(b.get("observed") or "failed"),
                release_id=_str_opt(b, "release_id"),
                version=int(ver) if ver is not None else None,
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_jobs(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.jobs",
            lambda: hub_dom.hub_jobs(state.cfg, str(_q1(qs, "repo") or ""), project_hub=_q1(qs, "project_hub")),
        )

    def hub_job(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        logs = _q1(qs, "logs", "1") in ("1", "true", "yes")
        return call_hub("hub.job", lambda: hub_dom.hub_job(state.cfg, str(_q1(qs, "id") or ""), logs=logs))

    def hub_job_cancel(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.job_cancel",
            lambda: hub_dom.hub_job_cancel(state.cfg, str(b.get("job_id") or ""), apply=bool(b.get("apply", False))),
        )

    def hub_deploy(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.deploy",
            lambda: hub_dom.hub_deploy(
                state.cfg,
                str(b.get("repo") or ""),
                project_hub=_str_opt(b, "project_hub"),
                ref=_str_opt(b, "ref"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_remote_diagnose(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.remote_diagnose",
            lambda: hub_dom.hub_remote_diagnose(
                state.cfg,
                str(b.get("repo") or ""),
                project_hub=_str_opt(b, "project_hub"),
                ref=_str_opt(b, "ref"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_publish(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.publish",
            lambda: hub_dom.hub_publish(
                state.cfg,
                str(b.get("project") or ""),
                repo=str(b.get("repo") or ""),
                project_hub=_str_opt(b, "project_hub"),
                create_repo=bool(b.get("create_repo", False)),
                branch=_str_opt(b, "branch"),
                message=_str_opt(b, "message"),
                env_root=_str_opt(b, "env_root"),
                target_platform=_str_opt(b, "target_platform"),
                target_labels=_list_opt(b, "target_labels"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_pull(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.pull",
            lambda: hub_dom.hub_pull(
                state.cfg,
                str(b.get("repo") or ""),
                project_hub=_str_opt(b, "project_hub"),
                ref=_str_opt(b, "ref"),
                as_name=_str_opt(b, "as_name"),
                overwrite=bool(b.get("overwrite", False)),
                with_deps=bool(b.get("with_deps", False)),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_deps_publish(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.deps_publish",
            lambda: hub_dom.hub_deps_publish(
                state.cfg,
                _list_opt(b, "files") or [],
                repo=_str_opt(b, "repo"),
                project_hub=_str_opt(b, "project_hub"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_deps_sync(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.deps_sync",
            lambda: hub_dom.hub_deps_sync(
                state.cfg,
                project=_str_opt(b, "project"),
                repo=_str_opt(b, "repo"),
                project_hub=_str_opt(b, "project_hub"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_runtime_publish(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.runtime_publish",
            lambda: hub_dom.hub_runtime_publish(
                state.cfg,
                str(b.get("source_root") or ""),
                repo=_str_opt(b, "repo"),
                project_hub=_str_opt(b, "project_hub"),
                profile=str(b.get("profile") or "minimal"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_runtime_pull(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.runtime_pull",
            lambda: hub_dom.hub_runtime_pull(
                state.cfg,
                str(b.get("repo") or ""),
                target_dir=str(b.get("target_dir") or ""),
                project_hub=_str_opt(b, "project_hub"),
                ref=_str_opt(b, "ref"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_assemble(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.assemble",
            lambda: hub_dom.hub_assemble(
                state.cfg,
                project_dir=str(b.get("project_dir") or ""),
                runtime_dir=str(b.get("runtime_dir") or ""),
                target_dir=str(b.get("target_dir") or ""),
                environment=_str_opt(b, "environment"),
                apply=bool(b.get("apply", False)),
            ),
        )

    def hub_search(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.search",
            lambda: hub_dom.hub_search(
                state.cfg,
                str(_q1(qs, "q") or ""),
                repo=_q1(qs, "repo"),
                project_hub=_q1(qs, "project_hub"),
                limit=int(_q1(qs, "limit", "20") or "20"),
            ),
        )

    def hub_knowledge_tree(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.knowledge_tree",
            lambda: hub_dom.hub_knowledge_tree(
                state.cfg,
                str(_q1(qs, "repo") or ""),
                project_hub=_q1(qs, "project_hub"),
                ref=_q1(qs, "ref"),
            ),
        )

    def hub_knowledge_page(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return call_hub(
            "hub.knowledge_page",
            lambda: hub_dom.hub_knowledge_page(
                state.cfg,
                str(_q1(qs, "repo") or ""),
                path=str(_q1(qs, "path") or ""),
                project_hub=_q1(qs, "project_hub"),
                ref=_q1(qs, "ref"),
            ),
        )

    def hub_ssh_plan(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ttl = int(b.get("ttl") or 600)
        port_raw = b.get("port")
        return call_hub(
            "hub.ssh",
            lambda: hub_dom.hub_ssh(
                state.cfg,
                str(b.get("environment") or ""),
                ttl=ttl,
                user=_str_opt(b, "user"),
                port=int(port_raw) if port_raw not in (None, "") else None,
                print_command=bool(b.get("print_command", True)),
                dry_run=bool(b.get("dry_run", True)),
            ),
        )


    def hub_project_summary(_b: dict[str, Any], qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        proj = _q1(qs, "project_hub")
        repos_res = hub_dom.hub_repos(state.cfg, project_hub=proj) if proj is not None else hub_dom.hub_repos(state.cfg)
        envs_res = hub_dom.hub_envs(state.cfg, project_hub=proj) if proj is not None else hub_dom.hub_envs(state.cfg)
        runners_res = hub_dom.hub_runners(state.cfg)
        return 200, {
            "ok": True,
            "data": {
                "project_hub": proj,
                "repositories": repos_res.data.get("repositories", []) if repos_res.returncode == 0 else [],
                "environments": envs_res.data.get("environments", []) if envs_res.returncode == 0 else [],
                "runners": runners_res.data.get("runners", []) if runners_res.returncode == 0 else [],
            },
        }

    def hub_compare_diff(b: dict[str, Any], _qs: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        pa = str(b.get("project_a") or "").strip()
        pb = str(b.get("project_b") or "").strip()
        return call_hub("project.diff", lambda: proj_dom.project_diff(state.cfg, pa, pb))

    state.route("GET", "/api/hub/status", hub_status)
    state.route("GET", "/api/hub/project-summary", hub_project_summary)
    state.route("POST", "/api/hub/compare/diff", hub_compare_diff)
    state.route("POST", "/api/hub/auth", hub_auth)
    state.route("GET", "/api/hub/projects", hub_projects)
    state.route("GET", "/api/hub/repos", hub_repos)
    state.route("GET", "/api/hub/envs", hub_envs)
    state.route("POST", "/api/hub/envs/create", hub_env_create)
    state.route("POST", "/api/hub/envs/update", hub_env_update)
    state.route("POST", "/api/hub/envs/delete", hub_env_delete)
    state.route("GET", "/api/hub/runners", hub_runners)
    state.route("POST", "/api/hub/runners/register", hub_runner_register)
    state.route("GET", "/api/hub/releases", hub_releases)
    state.route("POST", "/api/hub/releases/publish", hub_release_publish)
    state.route("POST", "/api/hub/deployments/deploy", hub_release_deploy)
    state.route("POST", "/api/hub/deployments/rollout", hub_release_rollout)
    state.route("GET", "/api/hub/deployments", hub_deployments)
    state.route("GET", "/api/hub/deployment", hub_deployment)
    state.route("POST", "/api/hub/deployments/rollback", hub_deployment_rollback)
    state.route("POST", "/api/hub/deployments/cancel", hub_deployment_cancel)
    state.route("POST", "/api/hub/deployments/reconcile", hub_deployment_reconcile)
    state.route("GET", "/api/hub/jobs", hub_jobs)
    state.route("GET", "/api/hub/job", hub_job)
    state.route("POST", "/api/hub/jobs/cancel", hub_job_cancel)
    state.route("POST", "/api/hub/jobs/deploy", hub_deploy)
    state.route("POST", "/api/hub/jobs/remote-diagnose", hub_remote_diagnose)
    state.route("POST", "/api/hub/assets/publish", hub_publish)
    state.route("POST", "/api/hub/assets/pull", hub_pull)
    state.route("POST", "/api/hub/assets/deps-publish", hub_deps_publish)
    state.route("POST", "/api/hub/assets/deps-sync", hub_deps_sync)
    state.route("POST", "/api/hub/assets/runtime-publish", hub_runtime_publish)
    state.route("POST", "/api/hub/assets/runtime-pull", hub_runtime_pull)
    state.route("POST", "/api/hub/assets/assemble", hub_assemble)
    state.route("GET", "/api/hub/knowledge/search", hub_search)
    state.route("GET", "/api/hub/knowledge/tree", hub_knowledge_tree)
    state.route("GET", "/api/hub/knowledge/page", hub_knowledge_page)
    state.route("POST", "/api/hub/ssh/plan", hub_ssh_plan)



def _proxy_hub_v1(handler: BaseHTTPRequestHandler, state: ServerBridgeState, method: str, full_path: str) -> None:
    settings = hc.load_hub_settings(state.cfg)
    if not settings.server_url:
        raw = json.dumps({"ok": False, "error": "Hub server URL not configured"}).encode("utf-8")
        handler.send_response(400)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
        return

    target_url = settings.server_url.rstrip("/") + full_path
    length = int(handler.headers.get("Content-Length") or "0")
    body = handler.rfile.read(length) if length > 0 else None
    headers: dict[str, str] = {}
    if settings.token:
        headers["Authorization"] = f"Bearer {settings.token}"
    if handler.headers.get("Content-Type"):
        headers["Content-Type"] = handler.headers["Content-Type"]
    if handler.headers.get("If-Match"):
        headers["If-Match"] = handler.headers["If-Match"]

    req = urllib.request.Request(target_url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            resp_bytes = resp.read()
            ctype = resp.headers.get("Content-Type") or "application/json; charset=utf-8"
            handler.send_response(resp.status)
            handler.send_header("Content-Type", ctype)
            handler.send_header("Content-Length", str(len(resp_bytes)))
            handler.end_headers()
            handler.wfile.write(resp_bytes)
    except urllib.error.HTTPError as e:
        err_bytes = e.read()
        ctype = e.headers.get("Content-Type") or "application/json; charset=utf-8"
        handler.send_response(e.code)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(err_bytes)))
        handler.end_headers()
        handler.wfile.write(err_bytes)
    except Exception as exc:
        raw = json.dumps({"ok": False, "error": f"Hub proxy error: {exc}"}).encode("utf-8")
        handler.send_response(502)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

def make_handler(state: ServerBridgeState) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            tok = self.headers.get("X-Server-Token", "")
            if auth == f"Bearer {state.token}" or tok == state.token:
                return True
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
            return False

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path.startswith("/api/v1/"):
                if not self._check_auth():
                    return
                _proxy_hub_v1(self, state, method, self.path)
                return

            if path.startswith("/api/"):
                if path != "/api/health" and not self._check_auth():
                    return
                body: dict[str, Any] = {}
                if method == "POST":
                    try:
                        body = self._read_json()
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                        return
                res = state.dispatch(method, path, body, qs)
                if res is None:
                    self._send_json(404, {"ok": False, "error": f"Unknown route: {method} {path}"})
                    return
                code, payload = res
                self._send_json(code, payload)
                return

            # Serve built static frontend assets from server/dist
            rel = path.lstrip("/") or "index.html"
            target = (state.static_dir / rel).resolve()
            if not str(target).startswith(str(state.static_dir)) or not target.is_file():
                target = state.static_dir / "index.html"
            if not target.is_file():
                self._send_json(404, {"ok": False, "error": "server/dist/index.html not built"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PUT(self) -> None:
            self._handle("PUT")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

    return _Handler


def start_bridge_in_background(
    state: ServerBridgeState,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[ThreadingHTTPServer, int, threading.Thread]:
    srv = ThreadingHTTPServer((host, port), make_handler(state))
    actual_port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="autovision-server-bridge")
    t.start()
    return srv, actual_port, t
