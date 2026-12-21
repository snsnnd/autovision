"""Local HTTP bridge for AutoVision Engineer Studio v2 (Hub Project Mgmt, Remote IPC Companion, Release History & Agent-First)."""

from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from vision_cli import daemon as daemon_mod
from vision_cli import history_store, xml_store
from vision_cli.envelope import CommandResult
from vision_cli.config import RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.domains import buffer as buffer_dom
from vision_cli.domains import experiment as exp_dom
from vision_cli.domains import hub as hub_dom
from vision_cli.domains import memo as memo_dom
from vision_cli.domains import project as project_dom
from vision_cli.domains import route as route_dom
from vision_cli.domains import script as script_dom
from vision_cli.domains import skill as skill_dom
from vision_cli.errors import CliError
from vision_cli.hub_client import load_hub_settings


def _to_payload(res: CommandResult) -> dict[str, Any]:
    return {"ok": res.returncode == 0, "data": res.data, "error": res.error}


def _scan_local_projects(project_dir: Path) -> list[dict[str, Any]]:
    if not project_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(project_dir.iterdir()):
        if entry.is_file() and entry.suffix.lower() in {".mvproj", ".xml", ".proj"}:
            items.append({
                "name": entry.stem,
                "path": str(entry),
                "kind": "file",
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.stat().st_mtime)),
            })
        elif entry.is_dir() and not entry.name.startswith("."):
            items.append({
                "name": entry.name,
                "path": str(entry),
                "kind": "dir",
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.stat().st_mtime)),
            })
    return items


@dataclass
class StudioBridgeState:
    """Persistent state for Engineer Studio."""

    dist_dir: Path
    bin_dir: str = ""
    project_dir: str = ""
    state_dir: str = ""
    engineer_name: str = field(default_factory=lambda: os.environ.get("AUTOVISION_ENGINEER", ""))
    active_project: str = ""
    active_target: str = "local"
    hub_server_override: str = ""
    hub_token_override: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self._load_settings()

    def runtime_cfg(self) -> RuntimeConfig:
        return RuntimeConfig.load(
            bin_dir=self.bin_dir or None,
            project_dir=self.project_dir or None,
            state_dir=self.state_dir or None,
        )

    def settings_path(self) -> Path:
        return self.runtime_cfg().state_dir / "studio_client.json"

    def is_initialized(self) -> bool:
        return self.settings_path().is_file()

    def _load_settings(self) -> None:
        try:
            p = RuntimeConfig.load().state_dir / "studio_client.json"
            if not p.is_file():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self.bin_dir = str(raw.get("bin_dir") or self.bin_dir)
            self.project_dir = str(raw.get("project_dir") or self.project_dir)
            self.state_dir = str(raw.get("state_dir") or self.state_dir)
            self.engineer_name = str(raw.get("engineer_name") or self.engineer_name)
            self.active_project = str(raw.get("active_project") or self.active_project)
            self.active_target = str(raw.get("active_target") or "local")
            self.hub_server_override = str(raw.get("hub_server") or "")
            self.hub_token_override = str(raw.get("hub_token") or "")
        except Exception:
            pass

    def save_settings(self) -> Path:
        p = self.settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "bin_dir": self.bin_dir,
            "project_dir": self.project_dir,
            "state_dir": self.state_dir,
            "engineer_name": self.engineer_name,
            "active_project": self.active_project,
            "active_target": self.active_target,
            "hub_server": self.hub_server_override,
            "hub_token": self.hub_token_override,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def probe_workspace(
        self,
        *,
        bin_dir: str | None = None,
        project_dir: str | None = None,
        state_dir: str | None = None,
    ) -> dict[str, Any]:
        cfg = RuntimeConfig.load(
            bin_dir=(bin_dir if bin_dir is not None else self.bin_dir) or None,
            project_dir=(project_dir if project_dir is not None else self.project_dir) or None,
            state_dir=(state_dir if state_dir is not None else self.state_dir) or None,
        )
        projects = _scan_local_projects(cfg.project_dir)
        return {
            "bin_dir": str(cfg.bin_dir),
            "project_dir": str(cfg.project_dir),
            "state_dir": str(cfg.state_dir),
            "exe_exists": cfg.exe_path.is_file(),
            "project_dir_exists": cfg.project_dir.is_dir(),
            "state_dir_exists": cfg.state_dir.is_dir(),
            "local_projects": projects,
        }

    def hub_args(self, cfg: RuntimeConfig) -> dict[str, Any]:
        settings = load_hub_settings(cfg)
        server = (self.hub_server_override or settings.server_url or "").rstrip("/")
        token = self.hub_token_override
        if server == (settings.server_url or "").rstrip("/"):
            token = token or settings.token
        if not server or not token:
            raise ValueError("请在工作区配置 Hub 地址和对应的访问令牌")
        return {"server": server, "token": token}

    def context_payload(self) -> dict[str, Any]:
        cfg = self.runtime_cfg()
        hub_settings = load_hub_settings(cfg)
        hub_server = self.hub_server_override or hub_settings.server_url or ""
        hub_configured = bool(hub_server and (self.hub_token_override or
            (hub_server.rstrip("/") == hub_settings.server_url and hub_settings.token)))
        daemon_ok = False
        daemon_port = 18790
        try:
            running = daemon_mod.connect_running_daemon(cfg)
            if running:
                daemon_ok = True
                daemon_port = int(running[0].get("port") or 18790)
        except Exception:
            pass
        ws = self.probe_workspace()
        local_names = [p["name"] for p in ws["local_projects"]]
        if not self.active_project and local_names:
            self.active_project = local_names[0]
        return {
            "first_run": not self.is_initialized(),
            "settings_file": str(self.settings_path()),
            "engineer_name": self.engineer_name or "未设置工程师姓名",
            "active_project": self.active_project,
            "active_target": self.active_target,
            "hub_server": hub_server,
            "hub_configured": hub_configured,
            "daemon_running": daemon_ok,
            "daemon_port": daemon_port,
            "workspace": ws,
            "capabilities": {
                "protocol_version": "v1",
                "hub_adapter": "rest_v1",
                "edge_transports": ["hub_runner_lease", "lan_daemon_direct", "ssh_tunnel"],
                "write_semantics": ["Unchanged", "Verified", "Rejected", "Mismatch", "Unknown"],
            },
        }

    def projects_manage_payload(self) -> dict[str, Any]:
        """Unified local + Hub Server project management list."""
        cfg = self.runtime_cfg()
        local_list = _scan_local_projects(cfg.project_dir)
        by_name: dict[str, dict[str, Any]] = {}
        for p in local_list:
            by_name[p["name"]] = {
                "name": p["name"],
                "local_exists": True,
                "local_path": p["path"],
                "mtime": p["mtime"],
                "hub_synced": False,
                "latest_version": "-",
                "bound_ipcs": [],
                "owner": self.engineer_name or "-",
                "description": "",
            }

        hub_err = ""
        try:
            res = hub_dom.hub_projects(cfg, **self.hub_args(cfg))
            hub_items = (res.data or {}).get("projects") or (res.data or {}).get("items") or []
            for hp in hub_items:
                if not isinstance(hp, dict):
                    continue
                name = str(hp.get("name") or hp.get("project_id") or "")
                if not name:
                    continue
                entry = by_name.setdefault(
                    name,
                    {
                        "name": name,
                        "local_exists": False,
                        "local_path": "",
                        "mtime": str(hp.get("updated_at") or "-"),
                        "hub_synced": True,
                        "latest_version": "-",
                        "bound_ipcs": [],
                        "owner": "-",
                        "description": "",
                    },
                )
                entry["hub_synced"] = True
                entry["latest_version"] = str(hp.get("latest_version") or hp.get("version") or "-")
                entry["bound_ipcs"] = list(hp.get("environments") or hp.get("bound_ipcs") or [])
                entry["owner"] = str(hp.get("owner") or entry["owner"])
                entry["description"] = str(hp.get("description") or "")
        except Exception as exc:
            hub_err = str(exc)

        return {
            "projects": list(by_name.values()),
            "hub_error": hub_err,
        }

    def remote_ipc_payload(self, project: str, target: str) -> dict[str, Any]:
        """Remote view of IPC Edge Client (waveform + sentinel timeline + health/freeze)."""
        cfg = self.runtime_cfg()
        points: list[dict[str, Any]] = []
        local = (target or self.active_target) == "local"
        daemon = daemon_mod.connect_running_daemon(cfg) if local else None
        if local and project:
            try:
                res = buffer_dom.buffer_list(cfg, project, limit=200, oldest=True)
                for idx, rec in enumerate((res.data or {}).get("records") or []):
                    val = rec.get("cycle_ms") or rec.get("duration_ms") or rec.get("score") or 0
                    points.append({
                        "index": idx,
                        "capture_id": rec.get("capture_id") or f"pt_{idx}",
                        "ts": rec.get("captured_iso") or "",
                        "value": float(val) if isinstance(val, (int, float)) else 0.0,
                        "unit": "ms",
                        "status": str(rec.get("status") or "OK").upper(),
                        "camera_id": rec.get("camera_id") or "-",
                        "image_path": str(rec.get("image_path") or rec.get("path") or ""),
                    })
            except Exception:
                pass

        events = history_store.query_events(cfg, project=project or None, limit=40) if local else []
        sentinel_logs = [
            {
                "ts": ev.get("ts") or "",
                "kind": ev.get("op") or "change",
                "summary": ev.get("summary") or str(ev.get("op") or ""),
                "write_state": ev.get("write_state") or "",
                "ok": ev.get("ok", True) is not False,
            }
            for ev in events[:20]
        ]

        return {
            "target": target or self.active_target,
            "project": project,
            "online": bool(daemon) if local else None,
            "production_freeze": None,
            "qapp_running": None,
            "daemon_port": daemon[0].get("port") if daemon else None,
            "waveform": {"project": project, "unit": "ms", "points": points},
            "sentinel_logs": sentinel_logs,
            "hardware": {
                "cpu_pct": None,
                "mem_pct": None,
                "disk_free_gb": None,
                "cameras_online": None,
            },
        }

    def releases_payload(self, project: str) -> dict[str, Any]:
        """Release history with per-version changes + fleet IPC alignment."""
        cfg = self.runtime_cfg()
        envs: list[Any] = []
        versions: list[dict[str, Any]] = []
        hub_err = ""
        try:
            res = hub_dom.hub_envs(cfg, **self.hub_args(cfg))
            envs = (res.data or {}).get("environments") or (res.data or {}).get("items") or []
        except Exception as exc:
            hub_err = str(exc)

        # Pull local audit events as fallback release history if Hub not connected
        events = history_store.query_events(cfg, project=project or None, limit=30)
        for idx, ev in enumerate(events):
            cmd = str(ev.get("op") or "")
            if ("publish" in cmd or "release" in cmd) and ev.get("ok") and ev.get("write_state") == "Verified":
                versions.append({
                    "version": str(ev.get("version") or f"rev-{len(events) - idx}"),
                    "published_at": str(ev.get("ts") or ""),
                    "author": str(ev.get("actor") or self.engineer_name or "工程师"),
                    "summary": str(ev.get("summary") or cmd),
                    "deployed_to": [],
                    "changes": [],
                })

        return {
            "project": project,
            "environments": envs,
            "versions": versions,
            "hub_error": hub_err,
        }

    def agent_traces(self, limit: int = 60) -> dict[str, Any]:
        cfg = self.runtime_cfg()
        events = history_store.query_events(cfg, limit=limit)
        traces: dict[str, list[dict[str, Any]]] = {}
        for ev in events:
            ev.setdefault("command", ev.get("op"))
            tid = str(ev.get("trace_id") or ev.get("event_id") or "standalone")
            traces.setdefault(tid, []).append(ev)
        grouped = [
            {
                "trace_id": tid,
                "steps": steps,
                "started_at": steps[-1].get("ts") if steps else "",
                "latest_at": steps[0].get("ts") if steps else "",
                "ok": all(s.get("ok", True) is not False for s in steps),
            }
            for tid, steps in list(traces.items())[:25]
        ]
        return {"events": events, "traces": grouped}

    def is_allowed_media_path(self, raw_path: str) -> Path | None:
        if not raw_path:
            return None
        try:
            target = Path(raw_path).resolve()
            if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff"} or not target.is_file():
                return None
            cfg = self.runtime_cfg()
            roots = [cfg.state_dir.resolve(), cfg.project_dir.resolve(), cfg.bin_dir.resolve()]
            if any(target.is_relative_to(r) for r in roots):
                return target
        except Exception:
            return None
        return None


def make_handler(state: StudioBridgeState) -> type[BaseHTTPRequestHandler]:
    class StudioBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8")) if body else {}

        def _serve_static(self, raw_path: str) -> None:
            rel = raw_path.lstrip("/") or "index.html"
            candidate = (state.dist_dir / rel).resolve()
            dist_root = state.dist_dir.resolve()
            if not candidate.is_relative_to(dist_root) or not candidate.is_file():
                candidate = dist_root / "index.html"
            if not candidate.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Studio frontend dist not built"})
                return
            mime, _ = mimetypes.guess_type(str(candidate))
            data = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            cfg = state.runtime_cfg()

            try:
                if path == "/api/studio/context":
                    self._send_json(200, {"ok": True, "data": state.context_payload()})
                    return

                if path == "/api/studio/media":
                    target = state.is_allowed_media_path(qs.get("path", [""])[0])
                    if not target:
                        self._send_json(404, {"ok": False, "error": "图像不存在或超出允许目录"})
                        return
                    mime, _ = mimetypes.guess_type(str(target))
                    data = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                # 1. Project Management (Hub + Local)
                if path == "/api/studio/projects/manage":
                    self._send_json(200, {"ok": True, "data": state.projects_manage_payload()})
                    return

                # 2. Current Project Detail (Topology + Bindings + Scripts + Studies)
                if path == "/api/studio/projects/current":
                    proj = qs.get("project", [state.active_project])[0]
                    info_data: dict[str, Any] = {}
                    routes_data: list[Any] = []
                    bindings: list[str] = []
                    scripts: list[Any] = []
                    studies: list[Any] = []
                    algos: list[Any] = []
                    if proj:
                        try:
                            info_data = project_dom.project_info(cfg, proj).data or {}
                        except Exception:
                            pass
                        try:
                            routes_data = (route_dom.route_list(cfg, proj).data or {}).get("routes") or []
                        except Exception:
                            pass
                        try:
                            file = cfg.resolve_project_file(proj)
                            mb = project_dom.scan_machine_bindings(cfg, file, xml_store.read_text(file))
                            bindings = list(dict.fromkeys(item["value"] for item in mb["findings"]))
                        except Exception:
                            pass
                        try:
                            scripts = script_dom.script_list(cfg, project=proj).data["scripts"]
                        except Exception:
                            pass
                    try:
                        studies = exp_dom.study_list(cfg, project=proj or None).data.get("studies") or []
                    except Exception:
                        pass
                    try:
                        algos = (algo_dom.algo_list(cfg).data or {}).get("algorithms") or []
                    except Exception:
                        pass
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                "project": proj,
                                "info": info_data,
                                "routes": routes_data,
                                "machine_bindings": bindings,
                                "scripts": scripts,
                                "studies": studies,
                                "algos": algos[:20],
                            },
                        },
                    )
                    return

                # 3. Remote IPC Edge View (Waveform + Sentinel + Health + Freeze)
                if path == "/api/studio/remote/ipc":
                    proj = qs.get("project", [state.active_project])[0]
                    target = qs.get("target", [state.active_target])[0]
                    self._send_json(200, {"ok": True, "data": state.remote_ipc_payload(proj, target)})
                    return

                # 4. Releases & Version History + Fleet
                if path == "/api/studio/releases":
                    proj = qs.get("project", [state.active_project])[0]
                    self._send_json(200, {"ok": True, "data": state.releases_payload(proj)})
                    return

                # 5. Knowledge, Memos & Agent Skills
                if path == "/api/studio/knowledge":
                    memos: list[Any] = []
                    skills: list[Any] = []
                    hub_pages: list[Any] = []
                    try:
                        memos = (memo_dom.memo_list(cfg).data or {}).get("memos") or []
                    except Exception:
                        pass
                    try:
                        skills = [{"name": topic} for topic in skill_dom.skill_list(cfg).data["topics"]]
                    except Exception:
                        pass
                    try:
                        repo = load_hub_settings(cfg).index_repo_id or state.active_project
                        kt = hub_dom.hub_knowledge_tree(cfg, repo=repo, **state.hub_args(cfg))
                        hub_pages = (kt.data or {}).get("pages") or (kt.data or {}).get("items") or []
                    except Exception:
                        pass
                    self._send_json(
                        200,
                        {"ok": True, "data": {"memos": memos, "skills": skills, "hub_pages": hub_pages}},
                    )
                    return

                # 6. Agent Traces
                if path == "/api/studio/agent/traces":
                    limit = int(qs.get("limit", ["60"])[0])
                    self._send_json(200, {"ok": True, "data": state.agent_traces(limit=limit)})
                    return

                if path.startswith("/api/"):
                    self._send_json(404, {"ok": False, "error": f"未知 Studio 接口: {path}"})
                    return

                self._serve_static(path)
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            if self.headers.get_content_type() != "application/json":
                self._send_json(415, {"ok": False, "error": "需要 JSON 请求"})
                return
            parsed = urlparse(self.path)
            path = parsed.path
            cfg = state.runtime_cfg()

            try:
                body = self._read_json()

                if path == "/api/studio/context/select":
                    if "active_project" in body:
                        state.active_project = str(body["active_project"])
                    if "active_target" in body:
                        state.active_target = str(body["active_target"])
                    if state.is_initialized():
                        state.save_settings()
                    self._send_json(200, {"ok": True, "data": state.context_payload()})
                    return

                if path == "/api/studio/workspace/probe":
                    probed = state.probe_workspace(
                        bin_dir=body.get("bin_dir"),
                        project_dir=body.get("project_dir"),
                        state_dir=body.get("state_dir"),
                    )
                    self._send_json(200, {"ok": True, "data": probed})
                    return

                if path == "/api/studio/onboarding/complete":
                    if "engineer_name" in body:
                        state.engineer_name = str(body["engineer_name"]).strip()
                    if "bin_dir" in body:
                        state.bin_dir = str(body["bin_dir"]).strip()
                    if "project_dir" in body:
                        state.project_dir = str(body["project_dir"]).strip()
                    if "state_dir" in body:
                        state.state_dir = str(body["state_dir"]).strip()
                    if "hub_server" in body:
                        if state.hub_server_override != str(body["hub_server"]).strip():
                            state.hub_token_override = ""
                        state.hub_server_override = str(body["hub_server"]).strip()
                    if body.get("hub_token"):
                        state.hub_token_override = str(body["hub_token"]).strip()
                    saved = state.save_settings()
                    self._send_json(200, {"ok": True, "data": {"saved_to": str(saved), "context": state.context_payload()}})
                    return

                if path == "/api/studio/projects/publish":
                    proj = str(body.get("project") or state.active_project).strip()
                    note = str(body.get("note") or "").strip()
                    if not proj:
                        self._send_json(400, {"ok": False, "error": "请先选择要发布的工程"})
                        return
                    repo = str(body.get("repo") or proj).strip()
                    res = hub_dom.hub_publish(cfg, proj, repo=repo, message=note or None,
                                              apply=body.get("apply") is True, **state.hub_args(cfg))
                    self._send_json(200, _to_payload(res))
                    return

                if path == "/api/studio/knowledge/memo":
                    key = str(body.get("key", "")).strip()
                    value = str(body.get("value", "")).strip()
                    if not key or not value:
                        self._send_json(400, {"ok": False, "error": "经验标题与内容不能为空"})
                        return
                    res = memo_dom.memo_set(cfg, key=key, text=value)
                    self._send_json(200, _to_payload(res))
                    return

                self._send_json(404, {"ok": False, "error": f"未知 Studio POST 接口: {path}"})
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return StudioBridgeHandler


def start_bridge_server(dist_dir: Path, port: int = 0) -> tuple[ThreadingHTTPServer, StudioBridgeState, int]:
    state = StudioBridgeState(dist_dir=dist_dir)
    handler = make_handler(state)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="studio-bridge-http", daemon=True)
    thread.start()
    return server, state, actual_port
