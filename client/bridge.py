"""Local authenticated HTTP bridge backing the VisionCLI Studio desktop client."""

from __future__ import annotations

import contextlib
import io
import json
import mimetypes
import os
import secrets
import shlex
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from vision_cli import catalog
from vision_cli import hub_bundle as hb
from vision_cli import hub_client as hc
from vision_cli import hub_runner as hr
from vision_cli.config import ASSET_ROOT, RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.domains import buffer as buf_dom
from vision_cli.domains import cam as cam_dom
from vision_cli.domains import comm as comm_dom
from vision_cli.domains import comp as comp_dom
from vision_cli.domains import daemon as daemon_dom
from vision_cli.domains import diagnose as diag_dom
from vision_cli.domains import doc as doc_dom
from vision_cli.domains import doctor as doctor_dom
from vision_cli.domains import flow as flow_dom
from vision_cli.domains import history as hist_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import hub as hub_dom
from vision_cli.domains import memo as memo_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import route as route_dom
from vision_cli.domains import runtime as rt_dom
from vision_cli.domains import script as script_dom
from vision_cli.domains import state as state_dom
from vision_cli.domains import tool as tool_dom
from vision_cli.envelope import CommandResult
from vision_cli.errors import CliError

_CLI_EXEC_LOCK = threading.Lock()


class _CaptureStringIO(io.StringIO):
    """StringIO supporting no-op `reconfigure()` for in-process CLI capture."""

    def reconfigure(self, **kwargs: Any) -> None:
        return None


def _run_cli_argv(cfg: RuntimeConfig, raw_args: list[str]) -> dict[str, Any]:
    """Execute any vision_cli subcommand in-process and parse its JSON envelope."""
    from vision_cli import cli as cli_mod

    cleaned = [str(x) for x in raw_args if str(x).strip()]
    if not cleaned:
        return {"ok": False, "returncode": 2, "operation": "cli.exec", "phase": "parse", "data": {}, "error": "命令不能为空"}
    if cleaned[0] == "ui":
        return {"ok": False, "returncode": 2, "operation": "cli.exec", "phase": "parse", "data": {}, "error": "工作台内部禁止递归调用 ui 命令"}

    full_argv = [
        "--local",
        "--bin-dir",
        str(cfg.bin_dir),
        "--project-dir",
        str(cfg.project_dir),
        "--state-dir",
        str(cfg.state_dir),
        *cleaned,
    ]
    if "--json" not in full_argv and "--min-json" not in full_argv:
        full_argv.append("--json")

    buf_out = _CaptureStringIO()
    buf_err = _CaptureStringIO()
    with _CLI_EXEC_LOCK:
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            rc = int(cli_mod.main(full_argv))
    stdout_txt = buf_out.getvalue().strip()
    stderr_txt = buf_err.getvalue().strip()
    try:
        parsed = json.loads(stdout_txt)
        if isinstance(parsed, dict):
            parsed.setdefault("text", stdout_txt)
            return parsed
    except Exception:
        pass
    return {
        "ok": rc == 0,
        "returncode": rc,
        "operation": f"cli.{cleaned[0]}",
        "phase": "ok" if rc == 0 else "error",
        "data": {"stdout": stdout_txt, "stderr": stderr_txt},
        "text": stdout_txt or stderr_txt,
        "error": None if rc == 0 else (stderr_txt or stdout_txt or f"命令退出码 {rc}"),
    }


def default_static_dir() -> Path:
    """Resolve packaged or repo-local `client/dist` directory."""
    candidates = [
        Path(ASSET_ROOT) / "client" / "dist",
        Path(__file__).resolve().parent / "dist",
    ]
    for c in candidates:
        if (c / "index.html").is_file():
            return c
    return candidates[-1]


def _envelope_ok(op: str, res: CommandResult) -> dict[str, Any]:
    return {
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
        return int(exc.returncode), {
            "ok": False,
            "returncode": int(exc.returncode),
            "operation": op,
            "phase": exc.phase,
            "data": dict(getattr(exc, "details", None) or {}),
            "text": "",
            "error": str(exc),
        }
    return 1, {
        "ok": False,
        "returncode": 1,
        "operation": op,
        "phase": "error",
        "data": {},
        "text": "",
        "error": f"{type(exc).__name__}: {exc}",
    }


class ClientBridgeState:
    """Thread-safe application state shared across HTTP bridge handlers."""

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

        # Managed local Option A Runner worker state
        self._runner_thread: threading.Thread | None = None
        self._runner_stop = threading.Event()
        self._runner_status: dict[str, Any] = {
            "running": False,
            "started_at": None,
            "polls": 0,
            "executed": 0,
            "last_job_id": None,
            "last_state": None,
            "last_error": None,
        }
        self._runner_events: deque[dict[str, Any]] = deque(maxlen=120)

    def _prefs_path(self, cfg: RuntimeConfig | None = None) -> Path:
        c = cfg or self.cfg
        return c.state_dir / "client" / "prefs.json"

    def load_prefs(self) -> dict[str, Any]:
        p = self._prefs_path()
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def save_prefs(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            prefs = self.load_prefs()
            prefs.update(updates)
            p = self._prefs_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
            return prefs

    def update_paths(
        self,
        *,
        bin_dir: str | None = None,
        project_dir: str | None = None,
        state_dir: str | None = None,
    ) -> RuntimeConfig:
        with self._lock:
            cur = self.cfg
            next_cfg = RuntimeConfig.load(
                bin_dir=bin_dir.strip() if isinstance(bin_dir, str) and bin_dir.strip() else cur.bin_dir,
                project_dir=(
                    project_dir.strip()
                    if isinstance(project_dir, str) and project_dir.strip()
                    else (
                        str(Path(bin_dir.strip()) / "Project")
                        if isinstance(bin_dir, str) and bin_dir.strip() and not project_dir
                        else cur.project_dir
                    )
                ),
                state_dir=state_dir.strip() if isinstance(state_dir, str) and state_dir.strip() else cur.state_dir,
            )
            self.cfg = next_cfg
            return next_cfg

    def _append_runner_event(self, kind: str, message: str, extra: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._runner_events.appendleft(
                {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "kind": kind,
                    "message": message,
                    "extra": extra or {},
                }
            )

    def runner_status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._runner_thread is not None and self._runner_thread.is_alive()
            if not alive and self._runner_status.get("running"):
                self._runner_status["running"] = False
            rs = hc.load_runner_settings(self.cfg)
            return {
                **dict(self._runner_status),
                "running": alive,
                "config": rs.public_summary(config_path=hc.hub_runner_config_path(self.cfg)),
                "events": list(self._runner_events),
            }

    def start_runner(self, *, poll_seconds: float = 2.5) -> dict[str, Any]:
        with self._lock:
            if self._runner_thread is not None and self._runner_thread.is_alive():
                return self.runner_status()
            rs = hc.load_runner_settings(self.cfg)
            if not rs.server_url or not rs.token:
                raise CliError("本机尚未配置 Runner 凭据（请先注册或保存 hub/runner.json）", code="NOT_CONFIGURED")
            cfg_snapshot = self.cfg
            self._runner_stop.clear()
            self._runner_status.update(
                {
                    "running": True,
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "polls": 0,
                    "executed": 0,
                    "last_error": None,
                }
            )
            self._append_runner_event("system", f"本地 Runner 守护线程已启动 (node={rs.name or rs.runner_id})")

            def _worker() -> None:
                client = hc.HubClient.from_runner_config(cfg_snapshot)
                interval = max(0.5, float(poll_seconds))
                while not self._runner_stop.is_set():
                    try:
                        with self._lock:
                            self._runner_status["polls"] = int(self._runner_status.get("polls", 0)) + 1
                        res = hr.run_once(cfg_snapshot, client, heartbeat_seconds=15.0)
                        if res.get("claimed"):
                            st = str(res.get("state") or "")
                            jid = str(res.get("job_id") or "")
                            with self._lock:
                                self._runner_status["executed"] = int(self._runner_status.get("executed", 0)) + 1
                                self._runner_status["last_job_id"] = jid
                                self._runner_status["last_state"] = st
                                self._runner_status["last_error"] = res.get("error_message") or None
                            self._append_runner_event(
                                "job" if st == "succeeded" else "error",
                                f"执行 Job {jid[:8]} 结束 -> {st}",
                                res,
                            )
                            continue
                    except Exception as exc:
                        with self._lock:
                            self._runner_status["last_error"] = str(exc)
                        self._append_runner_event("error", f"轮询异常: {exc}")
                    deadline = time.monotonic() + interval
                    while not self._runner_stop.is_set() and time.monotonic() < deadline:
                        time.sleep(0.2)
                with self._lock:
                    self._runner_status["running"] = False
                self._append_runner_event("system", "本地 Runner 守护线程已停止")

            self._runner_thread = threading.Thread(target=_worker, name="vcli-client-runner", daemon=True)
            self._runner_thread.start()
            return self.runner_status()

    def stop_runner(self) -> dict[str, Any]:
        with self._lock:
            self._runner_stop.set()
            t = self._runner_thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        return self.runner_status()

    def is_allowed_media_path(self, raw_path: str) -> Path | None:
        raw = str(raw_path or "").strip()
        if not raw:
            return None
        try:
            target = Path(raw).resolve()
        except OSError:
            return None
        if not target.is_file():
            return None
        if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".json", ".md", ".txt"}:
            return None
        cfg = self.cfg
        roots = [cfg.state_dir.resolve(), cfg.project_dir.resolve(), cfg.backup_dir.resolve(), cfg.evidence_dir.resolve()]
        if any(target.is_relative_to(root) for root in roots):
            return target
        return None


def _dispatch_api(
    state: ClientBridgeState,
    method: str,
    path: str,
    query: dict[str, list[str]],
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    cfg = state.cfg

    def q1(key: str, default: str = "") -> str:
        vals = query.get(key)
        return str(vals[0]) if vals else default

    def qbool(key: str, default: bool = False) -> bool:
        val = q1(key, "").strip().lower()
        if not val:
            return default
        return val in ("1", "true", "yes", "on")

    try:
        if method == "GET" and path == "/api/bootstrap":
            hub_cfg = hc.load_hub_settings(cfg).public_summary(config_path=hc.hub_config_path(cfg))
            host_data = host_dom.host_status(cfg).data
            runner_data = state.runner_status()
            proj_count = 0
            proj_err = None
            try:
                proj_count = len(proj_dom.project_list(cfg).data.get("projects") or [])
            except Exception as exc:
                proj_err = str(exc)
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "client.bootstrap",
                "phase": "ok",
                "data": {
                    "paths": {
                        "bin_dir": str(cfg.bin_dir),
                        "project_dir": str(cfg.project_dir),
                        "state_dir": str(cfg.state_dir),
                        "com_dll_dir": str(cfg.com_dll_dir),
                    },
                    "host": host_data,
                    "hub": hub_cfg,
                    "runner": runner_data,
                    "projects_count": proj_count,
                    "projects_error": proj_err,
                    "prefs": state.load_prefs(),
                },
                "error": None,
            }

        if method == "POST" and path == "/api/settings/paths":
            next_cfg = state.update_paths(
                bin_dir=body.get("bin_dir"),
                project_dir=body.get("project_dir"),
                state_dir=body.get("state_dir"),
            )
            if isinstance(body.get("prefs"), dict):
                state.save_prefs(body["prefs"])
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "client.settings_paths",
                "phase": "ok",
                "data": {
                    "bin_dir": str(next_cfg.bin_dir),
                    "project_dir": str(next_cfg.project_dir),
                    "state_dir": str(next_cfg.state_dir),
                    "prefs": state.load_prefs(),
                },
                "error": None,
            }

        # --- Local Projects, Diagnose & NG Buffer ---
        if method == "GET" and path == "/api/projects":
            if not cfg.project_dir.is_dir():
                return 200, {
                    "ok": True,
                    "returncode": 0,
                    "operation": "client.projects",
                    "phase": "ok",
                    "data": {
                        "project_dir": str(cfg.project_dir),
                        "projects": [],
                        "missing_dir": True,
                    },
                    "error": None,
                }
            plist = proj_dom.project_list(cfg).data
            bmap: dict[str, dict[str, Any]] = {}
            try:
                for row in buf_dom.buffer_projects(cfg).data.get("projects") or []:
                    bmap[str(row.get("project") or "")] = row
            except Exception:
                pass
            enriched = []
            for p in plist.get("projects") or []:
                buf = bmap.get(str(p.get("name") or ""))
                enriched.append({**p, "buffer": buf})
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "client.projects",
                "phase": "ok",
                "data": {"project_dir": plist.get("project_dir"), "projects": enriched},
                "error": None,
            }

        if method == "GET" and path == "/api/projects/detail":
            name = q1("name")
            info = proj_dom.project_info(cfg, name, compact=False).data
            val = proj_dom.project_validate(cfg, name, strict=True, with_resources=True).data
            diag = diag_dom.diagnose_project(cfg, name, compact=True).data
            buf = buf_dom.buffer_list(cfg, name, limit=24).data
            memos = memo_dom.memo_list(cfg, project=name).data
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "client.project_detail",
                "phase": "ok",
                "data": {"info": info, "validate": val, "diagnose": diag, "buffer": buf, "memos": memos},
                "error": None,
            }

        if method == "POST" and path == "/api/projects/diagnose":
            name = str(body.get("project") or "").strip()
            live = bool(body.get("live", False))
            diag_res = diag_dom.diagnose_project(cfg, name, live=live)
            collage_data: dict[str, Any] | None = None
            try:
                out_png = cfg.state_dir / "client" / "collages" / f"{name}_ng_collage.png"
                out_png.parent.mkdir(parents=True, exist_ok=True)
                collage_data = buf_dom.buffer_collage(cfg, name, out=str(out_png), limit=9).data
            except Exception:
                collage_data = None
            return 200, {
                "ok": diag_res.returncode == 0,
                "returncode": diag_res.returncode,
                "operation": "diagnose.project",
                "phase": diag_res.phase,
                "data": {"diagnose": diag_res.data, "collage": collage_data},
                "error": diag_res.error,
            }

        # --- Hub Config & Overview ---
        if method == "POST" and path == "/api/hub/auth":
            res = hub_dom.hub_auth(
                cfg,
                server=body.get("server") or None,
                username=body.get("username") or None,
                token=body.get("token") or None,
                default_project=body.get("default_project") or None,
                deps_repo=body.get("deps_repo") or None,
                index_repo=body.get("index_repo") or None,
                clear=bool(body.get("clear", False)),
                apply=bool(body.get("apply", False)),
            )
            # If user passed password alongside username in UI, verify via HubClient directly
            if body.get("username") and body.get("password"):
                server_url = hc.normalize_server_url(
                    str(body.get("server") or hc.load_hub_settings(cfg).server_url or "")
                )
                client = hc.HubClient(server_url)
                login_res = client.login(str(body["username"]), str(body["password"]))
                tok = str(login_res.get("access_token") or "")
                res = hub_dom.hub_auth(
                    cfg,
                    server=server_url,
                    token=tok,
                    default_project=body.get("default_project") or None,
                    deps_repo=body.get("deps_repo") or None,
                    index_repo=body.get("index_repo") or None,
                    apply=bool(body.get("apply", False)),
                )
                if isinstance(res.data, dict) and res.data.get("config"):
                    res.data["login_user"] = login_res.get("user")
            return 200, _envelope_ok("hub.auth", res)

        if method == "GET" and path == "/api/hub/overview":
            status_res = hub_dom.hub_status(cfg, check=qbool("check", True)).data
            projects: list[dict[str, Any]] = []
            repos: list[dict[str, Any]] = []
            runners: list[dict[str, Any]] = []
            envs: list[dict[str, Any]] = []
            runners_error: str | None = None
            if status_res.get("configured") and status_res.get("token_present"):
                try:
                    projects = hub_dom.hub_projects(cfg).data.get("projects") or []
                except Exception:
                    pass
                try:
                    repos = hub_dom.hub_repos(cfg).data.get("repositories") or []
                except Exception:
                    pass
                try:
                    envs = hub_dom.hub_envs(cfg).data.get("environments") or []
                except Exception:
                    pass
                try:
                    runners = hub_dom.hub_runners(cfg).data.get("runners") or []
                except Exception as exc:
                    runners_error = str(exc)
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "hub.overview",
                "phase": "ok",
                "data": {
                    "status": status_res,
                    "projects": projects,
                    "repositories": repos,
                    "environments": envs,
                    "runners": runners,
                    "runners_error": runners_error,
                },
                "error": None,
            }

        if method == "GET" and path == "/api/hub/search":
            res = hub_dom.hub_search(cfg, q1("q"), repo=q1("repo") or None, limit=int(q1("limit", "20") or 20))
            return 200, _envelope_ok("hub.search", res)

        if method == "GET" and path == "/api/hub/knowledge/tree":
            res = hub_dom.hub_knowledge_tree(cfg, q1("repo"), ref=q1("ref") or None)
            return 200, _envelope_ok("hub.knowledge_tree", res)

        if method == "GET" and path == "/api/hub/knowledge/page":
            res = hub_dom.hub_knowledge_page(cfg, q1("repo"), path=q1("path"), ref=q1("ref") or None)
            return 200, _envelope_ok("hub.knowledge_page", res)

        if method == "POST" and path == "/api/hub/publish":
            labels = [str(x) for x in (body.get("target_labels") or []) if str(x).strip()]
            res = hub_dom.hub_publish(
                cfg,
                str(body.get("project") or ""),
                repo=str(body.get("repo") or ""),
                project_hub=body.get("project_hub") or None,
                create_repo=bool(body.get("create_repo", False)),
                branch=body.get("branch") or None,
                message=body.get("message") or None,
                target_platform=body.get("target_platform") or None,
                target_labels=labels or None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.publish", res)

        if method == "POST" and path == "/api/hub/pull":
            res = hub_dom.hub_pull(
                cfg,
                str(body.get("repo") or ""),
                project_hub=body.get("project_hub") or None,
                ref=body.get("ref") or None,
                as_name=body.get("as_name") or None,
                with_deps=bool(body.get("with_deps", True)),
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.pull", res)

        if method == "POST" and path == "/api/hub/deps-sync":
            res = hub_dom.hub_deps_sync(
                cfg,
                project=body.get("project") or None,
                repo=body.get("repo") or None,
                project_hub=body.get("project_hub") or None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.deps_sync", res)

        # --- Releases, Environments, Deployments, Jobs ---
        if method == "GET" and path == "/api/hub/releases":
            res = hub_dom.hub_releases(cfg, q1("repo"), project_hub=q1("project_hub") or None)
            return 200, _envelope_ok("hub.releases", res)

        if method == "POST" and path == "/api/hub/release-publish":
            res = hub_dom.hub_release_publish(
                cfg,
                str(body.get("repo") or ""),
                build_job_id=str(body.get("build_job_id") or ""),
                version_label=str(body.get("version_label") or ""),
                project_hub=body.get("project_hub") or None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.release_publish", res)

        if method == "GET" and path == "/api/hub/envs":
            res = hub_dom.hub_envs(cfg, project_hub=q1("project_hub") or None)
            return 200, _envelope_ok("hub.envs", res)

        if method == "POST" and path == "/api/hub/env-create":
            labels = [str(x) for x in (body.get("labels") or []) if str(x).strip()]
            res = hub_dom.hub_env_create(
                cfg,
                str(body.get("slug") or ""),
                name=str(body.get("name") or ""),
                project_hub=body.get("project_hub") or None,
                description=str(body.get("description") or ""),
                platform=str(body.get("platform") or ""),
                labels=labels or None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.env_create", res)

        if method == "GET" and path == "/api/hub/deployments":
            res = hub_dom.hub_deployments(cfg, q1("env"), project_hub=q1("project_hub") or None)
            return 200, _envelope_ok("hub.deployments", res)

        if method == "GET" and path == "/api/hub/deployment":
            res = hub_dom.hub_deployment(cfg, q1("id"), logs=qbool("logs", True))
            return 200, _envelope_ok("hub.deployment", res)

        if method == "POST" and path == "/api/hub/release-deploy":
            res = hub_dom.hub_release_deploy(
                cfg,
                str(body.get("env") or ""),
                release_id=str(body.get("release_id") or ""),
                project_hub=body.get("project_hub") or None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.release_deploy", res)

        if method == "POST" and path == "/api/hub/deployment-rollback":
            res = hub_dom.hub_deployment_rollback(
                cfg,
                str(body.get("deployment_id") or ""),
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.deployment_rollback", res)

        if method == "POST" and path == "/api/hub/deployment-reconcile":
            observed = str(body.get("observed") or body.get("state") or "failed")
            res = hub_dom.hub_deployment_reconcile(
                cfg,
                str(body.get("deployment_id") or ""),
                observed=observed,
                release_id=body.get("release_id") or None,
                version=int(body["version"]) if body.get("version") is not None else None,
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.deployment_reconcile", res)

        if method == "GET" and path == "/api/hub/jobs":
            res = hub_dom.hub_jobs(cfg, q1("repo"), project_hub=q1("project_hub") or None)
            return 200, _envelope_ok("hub.jobs", res)

        if method == "GET" and path == "/api/hub/job":
            res = hub_dom.hub_job(cfg, q1("id"), logs=qbool("logs", True))
            return 200, _envelope_ok("hub.job", res)

        if method == "POST" and path == "/api/hub/job-download-artifacts":
            job_id = str(body.get("job_id") or "").strip()
            dl_dir = cfg.state_dir / "client" / "artifacts" / (job_id or "latest")
            dl_dir.mkdir(parents=True, exist_ok=True)
            res = hub_dom.hub_job(cfg, job_id, logs=True, download_artifacts=str(dl_dir))
            files = []
            for p in sorted(dl_dir.rglob("*")):
                if p.is_file():
                    files.append({"rel_path": p.relative_to(dl_dir).as_posix(), "path": str(p), "size": p.stat().st_size})
            payload = _envelope_ok("hub.job_artifacts", res)
            payload["data"] = {**(payload["data"] or {}), "files": files, "download_dir": str(dl_dir)}
            return 200, payload

        if method == "POST" and path == "/api/hub/deploy":
            res = hub_dom.hub_deploy(
                cfg,
                str(body.get("repo") or ""),
                project_hub=body.get("project_hub") or None,
                pipeline=str(body.get("pipeline") or ".hub/pipelines/deploy.json"),
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.deploy", res)

        if method == "POST" and path == "/api/hub/remote-diagnose":
            res = hub_dom.hub_remote_diagnose(
                cfg,
                str(body.get("repo") or ""),
                project_hub=body.get("project_hub") or None,
                pipeline=str(body.get("pipeline") or ".hub/pipelines/diagnose.json"),
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.remote_diagnose", res)

        if method == "POST" and path == "/api/hub/job-cancel":
            res = hub_dom.hub_job_cancel(cfg, str(body.get("job_id") or ""), apply=bool(body.get("apply", False)))
            return 200, _envelope_ok("hub.job_cancel", res)

        # --- Runners ---
        if method == "POST" and path == "/api/hub/runner-register":
            labels = [str(x) for x in (body.get("labels") or []) if str(x).strip()]
            res = hub_dom.hub_runner_register(
                cfg,
                str(body.get("name") or ""),
                platform=str(body.get("platform") or "windows-x64"),
                labels=labels or None,
                save=bool(body.get("save", True)),
                apply=bool(body.get("apply", False)),
            )
            return 200, _envelope_ok("hub.runner_register", res)

        if method == "GET" and path == "/api/runner/status":
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "runner.status",
                "phase": "ok",
                "data": state.runner_status(),
                "error": None,
            }

        if method == "POST" and path == "/api/runner/start":
            st = state.start_runner(poll_seconds=float(body.get("poll_seconds", 2.5)))
            return 200, {"ok": True, "returncode": 0, "operation": "runner.start", "phase": "ok", "data": st, "error": None}

        if method == "POST" and path == "/api/runner/stop":
            st = state.stop_runner()
            return 200, {"ok": True, "returncode": 0, "operation": "runner.stop", "phase": "ok", "data": st, "error": None}

        if method == "POST" and path == "/api/runner/once":
            res = hub_dom.hub_runner_run(cfg, once=True)
            if res.data.get("claimed"):
                st = str(res.data.get("state") or "")
                jid = str(res.data.get("job_id") or "")
                state._append_runner_event("job" if st == "succeeded" else "error", f"单步执行 {jid[:8]} -> {st}", res.data)
            else:
                state._append_runner_event("system", "单步轮询空闲（无匹配任务）")
            return 200, _envelope_ok("hub.runner_run", res)

        # --- Engine-Agnostic Workbench Adapters & Full CLI Capabilities ---
        if method == "GET" and path == "/api/workbench/adapters":
            doc_res = doctor_dom.doctor(cfg, native_probe=False).data
            adapters = [
                {
                    "id": "mvp",
                    "name": "MVPlatform 视觉引擎适配器",
                    "kind": "active",
                    "description": "通过离线 XML 模型、MVPScriptTest、18066 原生总线与 MVS 驱动协同，不锁定特定客户端版本。",
                    "capabilities": ["拓扑编辑", "C脚本仿真", "实时取图", "属性调参", "相机与通讯", "Hub 协同"],
                    "healthy": bool(doc_res.get("ok")),
                },
                {
                    "id": "acp",
                    "name": "ACP 平台扩展适配器槽位",
                    "kind": "extensible",
                    "description": "工作台采用平台中立契约；后续接入 ACP 只需挂载对应适配器驱动，界面与流程零重写。",
                    "capabilities": ["统一工程拓扑", "统一属性读写", "统一诊断制品"],
                    "healthy": True,
                },
            ]
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "workbench.adapters",
                "phase": "ok",
                "data": {"adapters": adapters, "doctor": doc_res},
                "error": None,
            }

        if method == "GET" and path == "/api/projects/topology":
            name = q1("name")
            info = proj_dom.project_info(cfg, name, compact=False).data
            comps = comp_dom.comp_list(cfg, name).data.get("components") or []
            val = proj_dom.project_validate(cfg, name, strict=True, with_resources=True).data
            diag = diag_dom.diagnose_project(cfg, name, compact=True).data
            buf = buf_dom.buffer_list(cfg, name, limit=24).data
            memos = memo_dom.memo_list(cfg, project=name).data
            rchk = route_dom.route_check(cfg, name).data
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "workbench.topology",
                "phase": "ok",
                "data": {
                    "info": info,
                    "components": comps,
                    "routes": info.get("routes") or [],
                    "route_check": rchk,
                    "validate": val,
                    "diagnose": diag,
                    "buffer": buf,
                    "memos": memos,
                },
                "error": None,
            }

        if method == "GET" and path == "/api/comp/info":
            res = comp_dom.comp_info(cfg, q1("project"), q1("comp"), compact=False)
            return 200, _envelope_ok("comp.info", res)

        if method == "POST" and path == "/api/comp/set":
            pairs = [str(x) for x in (body.get("pairs") or []) if str(x).strip()]
            res = comp_dom.comp_set(cfg, str(body.get("project") or ""), pairs, apply=bool(body.get("apply", False)))
            return 200, _envelope_ok("comp.set", res)

        if method == "GET" and path == "/api/scripts/list":
            res = script_dom.script_list(cfg, project=q1("project") or None, compact=False)
            return 200, _envelope_ok("script.list", res)

        if method == "GET" and path == "/api/scripts/read":
            res = script_dom.script_read(cfg, q1("script"), project=q1("project") or None)
            return 200, _envelope_ok("script.read", res)

        if method == "POST" and path == "/api/scripts/test":
            attrs = [str(x) for x in (body.get("attrs") or []) if str(x).strip()]
            res = script_dom.script_test(
                cfg,
                str(body.get("script") or ""),
                project=body.get("project") or None,
                attrs=attrs or None,
                compact=False,
            )
            return 200, _envelope_ok("script.test", res)

        if method == "GET" and path == "/api/catalog/list":
            res = algo_dom.algo_list(
                cfg,
                category=q1("category") or None,
                search=q1("search") or None,
                include_all=True,
                compact=False,
            )
            try:
                summary = catalog.summarize_catalog(catalog.list_types(cfg, include_internal=False))
            except Exception:
                summary = {"categories": []}
            payload = _envelope_ok("algo.list", res)
            payload["data"] = {**(payload["data"] or {}), "summary": summary}
            return 200, payload

        if method == "GET" and path == "/api/catalog/algo":
            res = algo_dom.algo_info(cfg, q1("name"), with_doc=True, compact=False)
            return 200, _envelope_ok("algo.info", res)

        if method == "GET" and path == "/api/doc/search":
            res = doc_dom.doc_search(cfg, q1("q"), limit=20)
            return 200, _envelope_ok("doc.search", res)

        if method == "GET" and path == "/api/doc/show":
            res = doc_dom.doc_show(cfg, q1("target"), max_chars=8000)
            return 200, _envelope_ok("doc.show", res)

        if method == "GET" and path == "/api/runtime/state":
            doc_d = doctor_dom.doctor(cfg, native_probe=False).data
            host_d = host_dom.host_status(cfg).data
            try:
                logs_d = host_dom.host_logs(cfg, tail=25).data
            except Exception:
                logs_d = {"lines": []}
            try:
                daemon_d = daemon_dom.daemon_status(cfg).data
            except Exception:
                daemon_d = {"running": False}
            try:
                collect_d = daemon_dom.collect_status(cfg).data
            except Exception:
                collect_d = {"jobs": []}
            try:
                hist_d = hist_dom.history_list(cfg, limit=25).data
                stats_d = hist_dom.history_stats(cfg).data
            except Exception:
                hist_d = {"events": []}
                stats_d = {}
            try:
                flows_d = flow_dom.flow_list(cfg).data
            except Exception:
                flows_d = {"flows": []}
            try:
                state_d = state_dom.state_status(cfg).data
            except Exception:
                state_d = {}
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "runtime.state",
                "phase": "ok",
                "data": {
                    "doctor": doc_d,
                    "host": host_d,
                    "host_logs": logs_d,
                    "daemon": daemon_d,
                    "collect": collect_d,
                    "history": hist_d,
                    "history_stats": stats_d,
                    "flows": flows_d,
                    "state_usage": state_d,
                },
                "error": None,
            }

        if method == "POST" and path == "/api/runtime/snap":
            comp_name = str(body.get("comp") or "").strip()
            proj_name = str(body.get("project") or "").strip() or None
            out_file = cfg.state_dir / "client" / "snaps" / f"snap_{int(time.time() * 1000)}.png"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            res = rt_dom.snap(cfg, comp_name, out=str(out_file), png=True, full_shape=True, project=proj_name)
            return 200, _envelope_ok("snap", res)

        if method == "GET" and path == "/api/devices/scan":
            nics = cam_dom.nic_list(cfg).data
            try:
                cams = cam_dom.cam_scan(cfg).data
            except Exception as exc:
                cams = {"error": str(exc), "cameras": []}
            try:
                serials = comm_dom.serial_list(cfg).data
            except Exception as exc:
                serials = {"error": str(exc), "ports": []}
            return 200, {
                "ok": True,
                "returncode": 0,
                "operation": "devices.scan",
                "phase": "ok",
                "data": {"nics": nics, "cameras": cams, "serials": serials},
                "error": None,
            }

        if method == "POST" and path == "/api/devices/tcp-test":
            res = comm_dom.tcp_test(
                cfg,
                str(body.get("host") or "127.0.0.1"),
                int(body.get("port") or 80),
                send=body.get("send") or None,
                timeout=float(body.get("timeout") or 2.0),
            )
            return 200, _envelope_ok("comm.tcp_test", res)

        if method == "POST" and path == "/api/cli/exec":
            raw_args = body.get("args")
            if isinstance(raw_args, list):
                argv = [str(x) for x in raw_args]
            else:
                cmd_str = str(body.get("command") or "").strip()
                argv = shlex.split(cmd_str, posix=(os.name != "nt"))
            res_payload = _run_cli_argv(cfg, argv)
            return 200, res_payload

        return 404, {
            "ok": False,
            "returncode": 2,
            "operation": "bridge.route",
            "phase": "error",
            "data": {},
            "text": "",
            "error": f"Unknown endpoint: {method} {path}",
        }
    except Exception as exc:
        code, env = _envelope_err(path.strip("/").replace("/", "."), exc)
        http_code = 400 if code == 2 else 422 if code == 3 else 500
        return http_code, env


def create_bridge_server(
    state: ClientBridgeState,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """Create a loopback HTTP server serving both static client assets and `/api/*`."""

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _send_file(self, file_path: Path, *, cache_control: str = "no-store") -> None:
            raw = file_path.read_bytes()
            ctype, _ = mimetypes.guess_type(str(file_path))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype = f"{ctype}; charset=utf-8"
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", cache_control)
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _check_auth(self, query: dict[str, list[str]]) -> bool:
            hdr = str(self.headers.get("X-Vcli-Bridge-Token") or "").strip()
            qtok = str((query.get("token") or [""])[0]).strip()
            return secrets.compare_digest(hdr or qtok, state.token)

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path or "/"
            query = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(200, {"ok": True, "service": "vision-client-bridge"})
                return

            if path.startswith("/api/"):
                if not self._check_auth(query):
                    self._send_json(401, {"ok": False, "error": "Unauthorized bridge request"})
                    return
                if path == "/api/media/file" and method == "GET":
                    target = state.is_allowed_media_path((query.get("path") or [""])[0])
                    if target is None:
                        self._send_json(404, {"ok": False, "error": "Media file not found or outside allowed root"})
                        return
                    self._send_file(target)
                    return

                body: dict[str, Any] = {}
                if method == "POST":
                    length = int(self.headers.get("Content-Length") or "0")
                    if length > 4 * 1024 * 1024:
                        self._send_json(413, {"ok": False, "error": "Payload too large"})
                        return
                    raw_body = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        parsed_body = json.loads(raw_body.decode("utf-8") or "{}")
                        if isinstance(parsed_body, dict):
                            body = parsed_body
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": f"Invalid JSON body: {exc}"})
                        return

                http_status, payload = _dispatch_api(state, method, path, query, body)
                self._send_json(http_status, payload)
                return

            # Serve built static bundle from client/dist
            rel = path.lstrip("/") or "index.html"
            candidate = (state.static_dir / rel).resolve()
            if not candidate.is_relative_to(state.static_dir) or not candidate.is_file():
                candidate = (state.static_dir / "index.html").resolve()
            if not candidate.is_file():
                self._send_json(
                    503,
                    {
                        "ok": False,
                        "error": f"Frontend bundle not found at {state.static_dir}. Run `pnpm run build` inside client/web.",
                    },
                )
                return
            self._send_file(candidate)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    server = ThreadingHTTPServer((host, int(port)), _Handler)
    server.daemon_threads = True
    return server


def start_bridge_in_background(
    state: ClientBridgeState,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[ThreadingHTTPServer, int, threading.Thread]:
    """Start loopback bridge in a background daemon thread and return `(server, port, thread)`."""
    server = create_bridge_server(state, host=host, port=port)
    actual_port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, name="vcli-client-bridge", daemon=True)
    thread.start()
    return server, actual_port, thread
