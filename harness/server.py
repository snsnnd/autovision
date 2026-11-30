"""Local HTTP + SSE backend server powering the Chinese Antigravity-style Harness Workbench UI."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
import mimetypes
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping

from vision_cli import catalog
from vision_cli import xml_store as xs
from vision_cli.config import DEFAULT_BIN_DIR, HARNESS_ROOT, RuntimeConfig
from vision_cli.domains import algo as algo_dom
from vision_cli.domains import diagnose as diag_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import project as proj_dom
from vision_cli.domains import route as route_dom

from .acceptance import AcceptanceSpec
from .agents import inspect_agents, runtime_agent_options, save_agent_configs
from .deployer import ProjectDeployer
from .executor import CliExecutor
from .gate import ExecutionPolicy
from .loop import LoopResult, VisionHarnessLoop
from .observability import analyze_project_observability
from .pipeline import (
    load_harness_prompts,
    load_pipeline_config,
    prompt_catalog,
    save_harness_prompts,
    save_pipeline_config,
)
from .share import build_project_brief_markdown, export_project_share_bundle
from .telemetry import check_public_internet, collect_and_push_telemetry
from .workspace import (
    analyze_workspace_with_agent,
    collect_project_images,
    detect_hot_reload,
    fast_project_summary,
    load_telemetry_settings,
    load_workspace,
    save_baseline,
    save_telemetry_settings,
    save_workspace,
)

UI_ASSETS_DIR = Path(__file__).resolve().parent / "ui_assets"


@dataclass(frozen=True)
class MvpLocation:
    """One MVPlatform installation / project directory pair."""

    loc_id: str
    name: str
    exe_path: str
    bin_dir: str
    project_dir: str
    removable: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "loc_id": self.loc_id,
            "name": self.name,
            "exe_path": self.exe_path,
            "bin_dir": self.bin_dir,
            "project_dir": self.project_dir,
            "removable": self.removable,
        }


def _make_loc_id(bin_dir: Path, project_dir: Path) -> str:
    digest = hashlib.sha1(f"{bin_dir.resolve()}|{project_dir.resolve()}".lower().encode("utf-8")).hexdigest()
    return f"loc_{digest[:8]}"


def _discover_exes_under(root_dir: Path, *, max_depth: int = 6) -> list[Path]:
    found: list[Path] = []
    if not root_dir.is_dir():
        return found
    skip_dirs = {"backupproject", ".state", "__pycache__", ".git", "node_modules", "build_tmp", "dist"}
    for cur_root, dirnames, filenames in os.walk(root_dir):
        cur_path = Path(cur_root)
        rel_depth = len(cur_path.relative_to(root_dir).parts)
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs and rel_depth < max_depth]
        for fn in filenames:
            if fn.lower() == "mvplatform.exe":
                found.append((cur_path / fn).resolve())
    return sorted(found, key=lambda p: str(p).lower())


@dataclass
class RunSession:
    run_id: str
    goal: str
    project: str
    agent: str
    loc_id: str
    bin_dir: Path
    project_dir: Path
    reference_project: str | None
    allow_apply: bool
    allow_live: bool
    auto_approve: bool
    overwrite: bool
    evidence_dir: Path
    share_dir: Path
    created_at: float = field(default_factory=time.time)
    status: str = "running"  # "running" | "pending_human_review" | "approved" | "blocked" | "error"
    events: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    _cond: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def push_event(self, ev: Mapping[str, Any]) -> None:
        item = {"ts": time.time(), **dict(ev)}
        with self._cond:
            self.events.append(item)
            self._cond.notify_all()

    def finish(self, *, status: str, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        with self._cond:
            self.status = status
            self.result = result
            self.error = error
            self._cond.notify_all()

    def summary_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "project": self.project,
            "agent": self.agent,
            "loc_id": self.loc_id,
            "bin_dir": str(self.bin_dir),
            "project_dir": str(self.project_dir),
            "reference_project": self.reference_project,
            "status": self.status,
            "created_at": self.created_at,
            "event_count": len(self.events),
            "error": self.error,
        }

    def detail_dict(self) -> dict[str, Any]:
        with self._cond:
            return {
                **self.summary_dict(),
                "evidence_dir": str(self.evidence_dir),
                "share_dir": str(self.share_dir),
                "events": list(self.events),
                "result": self.result,
            }


class RunManager:
    """Thread-safe lifecycle, multi-MVP location registry & SSE manager."""

    def __init__(
        self,
        harness_root: str | Path = HARNESS_ROOT,
        *,
        bin_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
        state_dir: str | Path | None = None,
        loop_factory: Callable[..., VisionHarnessLoop] | None = None,
    ) -> None:
        self.harness_root = Path(harness_root).resolve()
        self.cfg = RuntimeConfig.load(bin_dir=bin_dir, project_dir=project_dir, state_dir=state_dir)
        self.loop_factory = loop_factory
        self._lock = threading.Lock()
        self._runs: dict[str, RunSession] = {}
        self._allowed_image_roots: set[Path] = set()
        self._locations_file = self.cfg.state_dir / "locations.json"
        self._locations: dict[str, MvpLocation] = {}
        self._init_locations()

    def register_image_dirs(self, dirs: list[str] | tuple[str, ...]) -> None:
        with self._lock:
            for d in dirs:
                if d and str(d).strip():
                    try:
                        self._allowed_image_roots.add(Path(str(d).strip()).resolve())
                    except Exception:
                        pass

    def _sync_removable(self) -> None:
        allow_del = len(self._locations) > 1
        for lid, loc in list(self._locations.items()):
            if loc.removable != allow_del:
                self._locations[lid] = replace(loc, removable=allow_del)

    def _init_locations(self) -> None:
        primary = MvpLocation(
            loc_id=_make_loc_id(self.cfg.bin_dir, self.cfg.project_dir),
            name=self.cfg.bin_dir.name,
            exe_path=str(self.cfg.exe_path),
            bin_dir=str(self.cfg.bin_dir),
            project_dir=str(self.cfg.project_dir),
            removable=False,
        )
        loaded_any = False
        if self._locations_file.is_file():
            try:
                saved = json.loads(self._locations_file.read_text(encoding="utf-8"))
                for item in saved if isinstance(saved, list) else []:
                    loc = MvpLocation(
                        loc_id=str(item["loc_id"]),
                        name=str(item["name"]),
                        exe_path=str(item["exe_path"]),
                        bin_dir=str(item["bin_dir"]),
                        project_dir=str(item["project_dir"]),
                        removable=bool(item.get("removable", True)),
                    )
                    self._locations[loc.loc_id] = loc
                    loaded_any = True
            except Exception:
                loaded_any = False
        if not loaded_any:
            self._locations[primary.loc_id] = primary
            if self.cfg.bin_dir.resolve() == DEFAULT_BIN_DIR.resolve():
                # First run in real workspace: auto-discover sibling MVPlatform.exe installations under D:\vision_work
                self.scan_locations(DEFAULT_BIN_DIR.parent)
        self.default_loc_id = primary.loc_id if primary.loc_id in self._locations else next(iter(self._locations))
        self._sync_removable()

    def _save_locations(self) -> None:
        self._sync_removable()
        self._locations_file.parent.mkdir(parents=True, exist_ok=True)
        payload = [loc.as_dict() for loc in self._locations.values()]
        self._locations_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def list_locations(self) -> list[MvpLocation]:
        with self._lock:
            return list(self._locations.values())

    def get_location(self, loc_id: str | None) -> MvpLocation:
        with self._lock:
            if not loc_id or loc_id not in self._locations:
                return self._locations[self.default_loc_id]
            return self._locations[loc_id]

    def cfg_for(self, loc_id: str | None = None) -> RuntimeConfig:
        loc = self.get_location(loc_id)
        return RuntimeConfig.load(
            bin_dir=loc.bin_dir,
            project_dir=loc.project_dir,
            state_dir=self.cfg.state_dir,
        )

    def add_location(
        self,
        path_or_exe: str | Path,
        *,
        project_dir: str | Path | None = None,
        name: str | None = None,
    ) -> MvpLocation:
        raw = Path(str(path_or_exe).strip()).resolve()
        if raw.is_file():
            exe_path = raw
            bin_dir = raw.parent
        elif raw.is_dir():
            bin_dir = raw
            exe_path = raw / "MVPlatform.exe"
        else:
            raise FileNotFoundError(f"路径不存在: {raw}")

        proj_dir = Path(project_dir).resolve() if project_dir else (bin_dir / "Project").resolve()
        loc_id = _make_loc_id(bin_dir, proj_dir)
        default_label = (
            bin_dir.name if proj_dir == (bin_dir / "Project").resolve() else f"{bin_dir.name}/{proj_dir.name}"
        )
        existing_names = {l.name for lid, l in self._locations.items() if lid != loc_id}
        if not (name or "").strip() and default_label in existing_names:
            default_label = f"{bin_dir.parent.name}/{default_label}"
        label = (name or "").strip() or default_label
        loc = MvpLocation(
            loc_id=loc_id,
            name=label,
            exe_path=str(exe_path),
            bin_dir=str(bin_dir),
            project_dir=str(proj_dir),
            removable=True,
        )
        with self._lock:
            self._locations[loc_id] = loc
            self._save_locations()
        return loc

    def rename_location(self, loc_id: str, new_name: str) -> MvpLocation:
        clean = str(new_name or "").strip()
        if not clean:
            raise ValueError("位置名称不能为空")
        with self._lock:
            loc = self._locations.get(loc_id)
            if loc is None:
                raise KeyError(f"location not found: {loc_id}")
            updated = replace(loc, name=clean)
            self._locations[loc_id] = updated
            self._save_locations()
            return updated

    def remove_location(self, loc_id: str) -> bool:
        with self._lock:
            loc = self._locations.get(loc_id)
            if loc is None:
                raise KeyError(f"location not found: {loc_id}")
            if len(self._locations) <= 1:
                raise ValueError("至少需保留 1 个 MVP 位置，无法移除最后一个位置")
            del self._locations[loc_id]
            if self.default_loc_id == loc_id:
                self.default_loc_id = next(iter(self._locations))
            self._save_locations()
            return True

    def scan_locations(self, root_dir: str | Path | None = None) -> list[MvpLocation]:
        base = Path(root_dir).resolve() if root_dir else self.cfg.bin_dir.parent.resolve()
        exes = _discover_exes_under(base)
        added: list[MvpLocation] = []
        for exe in exes:
            bin_dir = exe.parent
            proj_dir = (bin_dir / "Project").resolve()
            loc_id = _make_loc_id(bin_dir, proj_dir)
            if loc_id not in self._locations:
                added.append(self.add_location(exe, project_dir=proj_dir))
        return added

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._runs.values(), key=lambda s: s.created_at, reverse=True)
            return [s.summary_dict() for s in items]

    def get_run(self, run_id: str) -> RunSession | None:
        with self._lock:
            return self._runs.get(run_id)

    def start_run(self, payload: Mapping[str, Any]) -> RunSession:
        goal = str(payload.get("goal") or "").strip()
        project = str(payload.get("project") or "").strip()
        if not goal or not project:
            raise ValueError("工程名与需求描述不能为空")

        loc = self.get_location(payload.get("loc_id"))
        lcfg = self.cfg_for(loc.loc_id)
        agent = str(payload.get("agent") or "pi")
        if agent not in ("cc", "pi", "opencode") or self.loop_factory is None:
            agent = "pi"
        saved_opts = runtime_agent_options(self.cfg.state_dir, agent)
        req_opts = dict(payload.get("agent_options") or {}) if isinstance(payload.get("agent_options"), Mapping) else {}
        merged_opts = {**saved_opts, **{k: v for k, v in req_opts.items() if v not in (None, "")}}
        harness_prompts = load_harness_prompts(self.cfg.state_dir)
        harness_pipeline = load_pipeline_config(self.cfg.state_dir)
        if agent == "pi":
            if not merged_opts.get("append_system_prompt") and harness_prompts.get("pi_append_system"):
                merged_opts["append_system_prompt"] = harness_prompts["pi_append_system"]
            if merged_opts.get("session_mode") == "project":
                safe_sess = re.sub(r"[^a-zA-Z0-9._-]+", "_", f"{loc.loc_id}_{project}").strip("_") or "default"
                merged_opts.setdefault("session_dir", str(self.cfg.state_dir / "pi_sessions"))
                merged_opts.setdefault("session_id", safe_sess)
        timeout_s = float(merged_opts.pop("timeout_s", payload.get("timeout_s", 180.0)) or 180.0)

        reference = payload.get("reference_project") or None
        allow_apply = bool(payload.get("allow_apply", False))
        allow_live = bool(payload.get("allow_live", False))
        auto_approve = bool(payload.get("auto_approve", False))
        overwrite = bool(payload.get("overwrite", False))
        plan_stage = next((s for s in harness_pipeline if s.get("id") == "plan_build"), {})
        default_iters = int((plan_stage.get("params") or {}).get("max_iterations") or 3)
        max_iters = int(payload.get("max_iterations") or default_iters)
        raw_acc = payload.get("acceptance")
        acceptance = AcceptanceSpec.from_mapping(raw_acc) if isinstance(raw_acc, Mapping) else None

        # Inject human-edited workspace requirements & any MVP hot-reload diffs before planning
        effective_goal = goal
        try:
            ws_target = load_workspace(self.cfg.state_dir, loc.loc_id, project)
            extra_blocks: list[str] = []
            if payload.get("requirements_text") or ws_target.get("confirmed"):
                req_txt = str(payload.get("requirements_text") or ws_target.get("requirements_text") or "").strip()
                plan_txt = str(payload.get("plan_notes") or ws_target.get("plan_notes") or "").strip()
                if req_txt:
                    extra_blocks.append(f"[人工确认的需求理解]\n{req_txt}")
                if plan_txt:
                    extra_blocks.append(f"[人工确认的方案要点与约束]\n{plan_txt}")
            for probe_name in filter(None, {project, reference}):
                try:
                    hr = detect_hot_reload(lcfg, loc.loc_id, probe_name, check_live=allow_live)
                    if hr.get("disk_changed"):
                        extra_blocks.append(
                            f"[MVP 热重载检测: {probe_name} 磁盘工程已被人工直接修改]\n"
                            f"{hr['disk_diff'].get('summary', '')}\n"
                            "请以磁盘最新 XML 属性与结构为事实基准，保留人工最新改动。"
                        )
                    if hr.get("unsaved_live_diffs"):
                        extra_blocks.append(
                            f"[MVP 运行态内存与磁盘差异: {probe_name}]\n"
                            + json.dumps(hr["unsaved_live_diffs"], ensure_ascii=False)
                        )
                except FileNotFoundError:
                    pass
            if extra_blocks:
                effective_goal = goal + "\n\n" + "\n\n".join(extra_blocks)
        except Exception:
            pass

        run_id = f"run_{time.strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
        ev_dir = self.cfg.state_dir / "ui_runs" / run_id / "evidence"
        sh_dir = self.cfg.state_dir / "ui_runs" / run_id / "share"
        session = RunSession(
            run_id=run_id,
            goal=goal,
            project=project,
            agent=agent,
            loc_id=loc.loc_id,
            bin_dir=Path(loc.bin_dir),
            project_dir=Path(loc.project_dir),
            reference_project=reference,
            allow_apply=allow_apply,
            allow_live=allow_live,
            auto_approve=auto_approve,
            overwrite=overwrite,
            evidence_dir=ev_dir,
            share_dir=sh_dir,
        )
        with self._lock:
            self._runs[run_id] = session

        def _worker() -> None:
            try:
                factory = self.loop_factory or VisionHarnessLoop
                if self.loop_factory is not None:
                    loop = factory(
                        self.harness_root,
                        agent=agent,
                        bin_dir=session.bin_dir,
                        project_dir=session.project_dir,
                        state_dir=self.cfg.state_dir,
                    )
                else:
                    loop = VisionHarnessLoop(
                        self.harness_root,
                        agent=agent,
                        agent_options=merged_opts,
                        bin_dir=session.bin_dir,
                        project_dir=session.project_dir,
                        state_dir=self.cfg.state_dir,
                    )
                run_kwargs: dict[str, Any] = {
                    "reference_project": reference,
                    "acceptance": acceptance,
                    "max_iterations": max_iters,
                    "allow_apply": allow_apply,
                    "allow_live": allow_live,
                    "auto_approve": auto_approve,
                    "overwrite": overwrite,
                    "evidence_dir": ev_dir,
                    "share_dir": sh_dir if allow_apply else None,
                    "timeout_s": timeout_s,
                    "on_event": session.push_event,
                }
                try:
                    sig_params = inspect.signature(loop.run).parameters
                    if "pipeline_config" in sig_params:
                        run_kwargs["pipeline_config"] = harness_pipeline
                    if "prompts" in sig_params:
                        run_kwargs["prompts"] = harness_prompts
                except Exception:
                    pass
                res: LoopResult = loop.run(effective_goal, project, **run_kwargs)
                if res.ok and allow_apply:
                    try:
                        save_baseline(lcfg, loc.loc_id, project)
                        bp = res.final_blueprint or {}
                        save_workspace(
                            self.cfg.state_dir,
                            loc.loc_id,
                            project,
                            plan_notes=(bp.get("rationale") or None),
                            source="ai",
                            change_summary=f"AI 闭环完成 ({agent}): {goal[:60]}",
                            details={"run_id": run_id, "nodes": len(bp.get("nodes") or [])},
                        )
                    except Exception:
                        pass
                status = res.review_status if res.ok else "blocked"
                session.finish(status=status, result=res.as_dict(), error=None if res.ok else res.reason)
            except Exception as exc:
                session.push_event({"stage": "error", "error": str(exc)})
                session.finish(status="error", error=str(exc))

        threading.Thread(target=_worker, name=f"harness-{run_id}", daemon=True).start()
        return session

    def approve_run(self, run_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        session = self.get_run(run_id)
        if session is None:
            raise KeyError(f"run not found: {run_id}")

        params = payload.get("params") or {}
        if not isinstance(params, Mapping):
            raise ValueError("params 必须为属性键值对对象")
        clean_params = {str(k).strip(): str(v) for k, v in params.items() if str(k).strip()}

        res_dict = session.result or {}
        advisory = res_dict.get("advisory_report")
        blueprint = res_dict.get("final_blueprint")
        ref = session.reference_project
        allowed = (session.project, ref) if ref else (session.project,)
        ex = CliExecutor(
            self.harness_root,
            policy=ExecutionPolicy.full(allowed_projects=allowed, allow_apply=True),
            bin_dir=session.bin_dir,
            project_dir=session.project_dir,
            state_dir=self.cfg.state_dir,
        )
        ev_dir = self.cfg.state_dir / "ui_runs" / run_id / "evidence_approved"
        deploy_out = ProjectDeployer(ex).deploy(
            session.project,
            best_params=clean_params or None,
            reference_project=ref,
            evidence_dir=ev_dir,
            share_dir=session.share_dir,
            qapp_ui_dir=payload.get("qapp_ui_dir"),
            goal=session.goal,
            blueprint=blueprint,
            advisory_report=advisory,
            review_status="approved",
        )
        session.push_event({"stage": "deploy", "project": session.project, "approved": True, "params": clean_params})
        if deploy_out.get("ok"):
            try:
                save_baseline(self.cfg_for(session.loc_id), session.loc_id, session.project)
                save_workspace(
                    self.cfg.state_dir,
                    session.loc_id,
                    session.project,
                    source="deploy",
                    change_summary=f"人工复核固化参数: {json.dumps(clean_params, ensure_ascii=False) if clean_params else '(无参数修改)'}",
                    details={"run_id": run_id, "params": clean_params},
                )
            except Exception:
                pass
            updated = dict(res_dict)
            updated["review_status"] = "approved"
            updated["final_deploy"] = deploy_out
            updated["evidence_dir"] = deploy_out.get("evidence_dir")
            session.finish(status="approved", result=updated)
        return deploy_out


def _safe_artifact_path(manager: RunManager, raw_path: str) -> Path | None:
    try:
        candidate = Path(raw_path).resolve()
    except Exception:
        return None
    if not candidate.is_file():
        return None
    allowed_roots = [
        manager.cfg.state_dir.resolve(),
        Path(tempfile.gettempdir()).resolve(),
        Path.cwd().resolve(),
    ]
    for loc in manager.list_locations():
        allowed_roots.append(Path(loc.project_dir).resolve())
    if candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
        with manager._lock:
            allowed_roots.extend(manager._allowed_image_roots)
    for root in allowed_roots:
        try:
            candidate.relative_to(root)
            return candidate
        except ValueError:
            continue
    return None


class HarnessWebServer:
    """Embedded HTTP/SSE server for the Vision Harness Workbench."""

    def __init__(
        self,
        manager: RunManager,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
    ) -> None:
        self.manager = manager
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self, *, open_browser: bool = False) -> tuple[str, int]:
        manager = self.manager

        def _loc_overview(loc: MvpLocation) -> dict[str, Any]:
            lcfg = manager.cfg_for(loc.loc_id)
            hst = host_dom.host_status(lcfg).data
            projs = proj_dom.project_list(lcfg).data.get("projects", []) if lcfg.project_dir.is_dir() else []
            return {
                **loc.as_dict(),
                "exe_exists": lcfg.exe_path.is_file(),
                "project_dir_exists": lcfg.project_dir.is_dir(),
                "host": hst,
                "projects": projs,
            }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, data: Any) -> None:
                body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_bytes(self, status: int, ctype: str, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                return json.loads(raw.decode("utf-8"))

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                loc_id = (qs.get("loc_id") or [None])[0]
                lcfg = manager.cfg_for(loc_id)

                try:
                    if path == "/" or path == "/index.html":
                        return self._serve_asset("index.html", "text/html; charset=utf-8")
                    if path == "/styles.css":
                        return self._serve_asset("styles.css", "text/css; charset=utf-8")
                    if path == "/app.js":
                        return self._serve_asset("app.js", "application/javascript; charset=utf-8")

                    if path == "/api/overview":
                        locs_data = [_loc_overview(loc) for loc in manager.list_locations()]
                        active_loc = next((x for x in locs_data if x["loc_id"] == manager.get_location(loc_id).loc_id), locs_data[0])
                        return self._send_json(200, {
                            "ok": True,
                            "active_loc_id": active_loc["loc_id"],
                            "host": active_loc["host"],
                            "locations": locs_data,
                            "projects": active_loc["projects"],
                            "runs": manager.list_runs(),
                            "agents": ["cc", "pi", "opencode"],
                        })

                    if path == "/api/locations":
                        return self._send_json(200, {
                            "ok": True,
                            "locations": [_loc_overview(loc) for loc in manager.list_locations()],
                        })

                    if path == "/api/projects":
                        return self._send_json(200, {"ok": True, "loc_id": manager.get_location(loc_id).loc_id, **proj_dom.project_list(lcfg).data})

                    if path.startswith("/api/projects/") and path.endswith("/hot-reload"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(loc_id).loc_id
                        check_live = (qs.get("live") or ["0"])[0].lower() in ("1", "true")
                        hr = detect_hot_reload(lcfg, eff_loc_id, proj, check_live=check_live)
                        hr.pop("snapshot", None)
                        return self._send_json(200, {"ok": True, **hr})

                    if path.startswith("/api/projects/") and path.count("/") == 3:
                        proj = urllib.parse.unquote(path.split("/", 3)[3])
                        eff_loc_id = manager.get_location(loc_id).loc_id
                        summary = fast_project_summary(lcfg, eff_loc_id, proj)
                        manager.register_image_dirs(
                            [b["value"] for b in summary.get("environment_bindings") or [] if b.get("property") == "图像文件夹路径"]
                        )
                        include_brief = (qs.get("include_brief") or ["0"])[0].lower() in ("1", "true")
                        payload_out: dict[str, Any] = {
                            "ok": True,
                            **summary,
                        }
                        if include_brief:
                            obs = analyze_project_observability(lcfg, proj)
                            brief_md, manifest = build_project_brief_markdown(lcfg, proj, obs_plan=obs)
                            payload_out["observability"] = obs
                            payload_out["brief_markdown"] = brief_md
                            payload_out["manifest"] = manifest
                        return self._send_json(200, payload_out)

                    if path == "/api/snap":
                        proj = (qs.get("project") or [""])[0].strip()
                        if not proj:
                            return self._send_json(400, {"ok": False, "error": "请指定 project 参数"})
                        try_live = (qs.get("live") or ["0"])[0].lower() in ("1", "true")
                        source_comp = (qs.get("source") or [""])[0].strip() or None
                        step_name = (qs.get("step") or [""])[0].strip() or None
                        with manager._lock:
                            runs_snap = [
                                s.detail_dict()
                                for s in sorted(manager._runs.values(), key=lambda x: x.created_at, reverse=True)
                            ]
                        res = collect_project_images(
                            lcfg,
                            proj,
                            source_comp=source_comp,
                            step_name=step_name,
                            try_live=try_live,
                            agent_runs=runs_snap,
                        )
                        manager.register_image_dirs(res.get("image_dirs") or [])
                        return self._send_json(200, res)

                    if path == "/api/algos":
                        lib = (qs.get("lib") or [None])[0]
                        cat = (qs.get("category") or [None])[0]
                        inc_all = (qs.get("all") or ["true"])[0].lower() != "false"
                        res = algo_dom.algo_list(lcfg, category=cat, lib_filter=lib, include_all=inc_all).data
                        libs = catalog.list_libraries(lcfg)
                        return self._send_json(200, {
                            "ok": True,
                            "loc_id": manager.get_location(loc_id).loc_id,
                            "libraries": libs,
                            **res,
                        })

                    if path.startswith("/api/algos/"):
                        algo_name = urllib.parse.unquote(path.split("/", 3)[3])
                        return self._send_json(200, {"ok": True, **algo_dom.algo_info(lcfg, algo_name).data})

                    if path.startswith("/api/diagnose/"):
                        proj = urllib.parse.unquote(path.split("/", 3)[3])
                        live = (qs.get("live") or ["true"])[0].lower() == "true"
                        res = diag_dom.diagnose_project(lcfg, proj, live=live).data
                        return self._send_json(200, {"ok": True, **res})

                    if path == "/api/agents":
                        include_legacy = (qs.get("all") or ["0"])[0] in ("1", "true")
                        return self._send_json(200, {"ok": True, **inspect_agents(manager.cfg.state_dir, include_legacy=include_legacy)})

                    if path == "/api/harness/config":
                        return self._send_json(200, {
                            "ok": True,
                            "pipeline": load_pipeline_config(manager.cfg.state_dir),
                            "prompts": load_harness_prompts(manager.cfg.state_dir),
                            "prompt_catalog": prompt_catalog(manager.cfg.state_dir),
                        })

                    if path == "/api/telemetry/config":
                        return self._send_json(200, {"ok": True, **load_telemetry_settings(manager.cfg.state_dir)})

                    if path == "/api/runs":
                        return self._send_json(200, {"ok": True, "runs": manager.list_runs()})

                    if path.startswith("/api/runs/") and path.endswith("/events"):
                        run_id = urllib.parse.unquote(path.split("/")[3])
                        return self._stream_events(run_id)

                    if path.startswith("/api/runs/") and path.count("/") == 3:
                        run_id = urllib.parse.unquote(path.split("/")[3])
                        sess = manager.get_run(run_id)
                        if sess is None:
                            return self._send_json(404, {"ok": False, "error": "run not found"})
                        return self._send_json(200, {"ok": True, "run": sess.detail_dict()})

                    if path == "/api/artifact":
                        raw_p = (qs.get("path") or [""])[0]
                        safe_p = _safe_artifact_path(manager, raw_p)
                        if safe_p is None:
                            return self._send_json(404, {"ok": False, "error": "artifact not found or out of scope"})
                        ctype, _ = mimetypes.guess_type(str(safe_p))
                        return self._send_bytes(200, ctype or "application/octet-stream", safe_p.read_bytes())

                    return self._send_json(404, {"ok": False, "error": f"not found: {path}"})
                except Exception as exc:
                    return self._send_json(400, {"ok": False, "error": str(exc)})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                try:
                    body = self._read_json()
                    if path == "/api/locations":
                        raw_path = body.get("exe_path") or body.get("bin_dir") or ""
                        if not str(raw_path).strip():
                            return self._send_json(400, {"ok": False, "error": "请提供 MVPlatform.exe 路径或所在目录"})
                        loc = manager.add_location(
                            raw_path,
                            project_dir=body.get("project_dir") or None,
                            name=body.get("name") or None,
                        )
                        return self._send_json(201, {"ok": True, "location": _loc_overview(loc)})

                    if path == "/api/locations/scan":
                        added = manager.scan_locations(body.get("root_dir") or None)
                        return self._send_json(200, {
                            "ok": True,
                            "added_count": len(added),
                            "locations": [_loc_overview(loc) for loc in manager.list_locations()],
                        })

                    if path.startswith("/api/locations/") and path.endswith("/rename"):
                        loc_id = urllib.parse.unquote(path.split("/")[3])
                        renamed = manager.rename_location(loc_id, str(body.get("name") or ""))
                        return self._send_json(200, {"ok": True, "location": _loc_overview(renamed)})

                    if path == "/api/agents":
                        agent_id = str(body.get("agent") or "pi")
                        values = body.get("values") or {}
                        if not isinstance(values, Mapping):
                            return self._send_json(400, {"ok": False, "error": "values 必须为对象"})
                        out = save_agent_configs(
                            manager.cfg.state_dir,
                            agent_id,
                            values,
                            default_agent=body.get("default_agent") or "pi",
                            sync_native=bool(body.get("sync_native", False)),
                        )
                        return self._send_json(200, out)

                    if path == "/api/harness/pipeline":
                        stages_payload = body.get("pipeline") if isinstance(body.get("pipeline"), list) else body.get("stages")
                        reset_flag = bool(body.get("reset", False))
                        updated_pipe = save_pipeline_config(
                            manager.cfg.state_dir,
                            stages_payload if isinstance(stages_payload, list) else None,
                            reset=reset_flag,
                        )
                        return self._send_json(200, {"ok": True, "pipeline": updated_pipe})

                    if path == "/api/harness/prompts":
                        updates = body.get("prompts") if isinstance(body.get("prompts"), Mapping) else body
                        reset_flag = bool(body.get("reset", False))
                        updated_prompts = save_harness_prompts(
                            manager.cfg.state_dir,
                            updates if isinstance(updates, Mapping) else None,
                            reset=reset_flag,
                        )
                        return self._send_json(200, {
                            "ok": True,
                            "prompts": updated_prompts,
                            "prompt_catalog": prompt_catalog(manager.cfg.state_dir),
                        })

                    if path == "/api/telemetry/config":
                        enabled = bool(body.get("enabled", False))
                        server_url = str(body.get("server_url") or "").strip()
                        probe_url = str(body.get("probe_url") or "https://www.baidu.com").strip()
                        last_res = None
                        if enabled:
                            proj = str(body.get("project") or "").strip()
                            if proj:
                                tcfg = manager.cfg_for(body.get("loc_id"))
                                last_res = collect_and_push_telemetry(
                                    tcfg,
                                    proj,
                                    server_url=server_url or None,
                                    probe_url=probe_url,
                                    live=bool(body.get("live", True)),
                                )
                            else:
                                last_res = {"ok": True, "internet": check_public_internet(probe_url), "sent": False}
                        cfg_out = save_telemetry_settings(
                            manager.cfg.state_dir,
                            {"enabled": enabled, "server_url": server_url, "probe_url": probe_url, "last_result": last_res},
                        )
                        return self._send_json(200, {"ok": True, **cfg_out})

                    if path == "/api/telemetry/check":
                        probe_url = str(body.get("probe_url") or "https://www.baidu.com")
                        out = check_public_internet(probe_url, timeout_s=float(body.get("timeout_s") or 3.0))
                        return self._send_json(200, {"ok": True, **out})

                    if path == "/api/telemetry/push":
                        proj = str(body.get("project") or "").strip()
                        if not proj:
                            return self._send_json(400, {"ok": False, "error": "请指定工程名 project"})
                        tcfg = manager.cfg_for(body.get("loc_id"))
                        out = collect_and_push_telemetry(
                            tcfg,
                            proj,
                            server_url=body.get("server_url") or None,
                            probe_url=str(body.get("probe_url") or "https://www.baidu.com"),
                            live=bool(body.get("live", True)),
                        )
                        return self._send_json(200, out)

                    if path.startswith("/api/projects/") and path.endswith("/workspace"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(body.get("loc_id")).loc_id
                        ws = save_workspace(
                            manager.cfg.state_dir,
                            eff_loc_id,
                            proj,
                            requirements_text=body.get("requirements_text"),
                            plan_notes=body.get("plan_notes"),
                            system_prompt=body.get("system_prompt"),
                            confirmed=body.get("confirmed"),
                            source=str(body.get("source") or "human"),
                            change_summary=body.get("change_summary") or ("人工确认需求并准备进入下一阶段" if body.get("confirmed") else "人工修订需求/方案说明"),
                        )
                        return self._send_json(200, {"ok": True, "workspace": ws})

                    if path.startswith("/api/projects/") and path.endswith("/ai-analyze"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(body.get("loc_id")).loc_id
                        lcfg = manager.cfg_for(eff_loc_id)
                        out = analyze_workspace_with_agent(
                            lcfg,
                            manager.cfg.state_dir,
                            eff_loc_id,
                            proj,
                            agent_id=str(body.get("agent") or "pi"),
                            agent_options=body.get("agent_options") if isinstance(body.get("agent_options"), Mapping) else None,
                            system_prompt=body.get("system_prompt") or None,
                            harness_root=manager.harness_root,
                        )
                        return self._send_json(200, out)

                    if path.startswith("/api/projects/") and path.endswith("/hot-reload/sync"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(body.get("loc_id")).loc_id
                        lcfg = manager.cfg_for(eff_loc_id)
                        hr = detect_hot_reload(lcfg, eff_loc_id, proj, check_live=False)
                        diff_sum = (hr.get("disk_diff") or {}).get("summary") or "人工同步 MVP 最新工程快照"
                        save_baseline(lcfg, eff_loc_id, proj)
                        cur_ws = load_workspace(manager.cfg.state_dir, eff_loc_id, proj)
                        updated_plan = cur_ws.get("plan_notes") or ""
                        if hr.get("disk_changed") and diff_sum:
                            tag_line = f"[MVP 热重载最新变更] {diff_sum}"
                            if tag_line not in updated_plan:
                                updated_plan = (updated_plan.rstrip() + "\n" + tag_line).strip()
                        ws = save_workspace(
                            manager.cfg.state_dir,
                            eff_loc_id,
                            proj,
                            plan_notes=updated_plan,
                            confirmed=False if hr.get("disk_changed") else cur_ws.get("confirmed"),
                            source="mvp_hot_reload",
                            change_summary=f"MVP 热重载同步: {diff_sum}",
                            details=hr.get("disk_diff"),
                        )
                        summary = fast_project_summary(lcfg, eff_loc_id, proj)
                        return self._send_json(200, {"ok": True, "workspace": ws, "diff": hr.get("disk_diff"), "project_data": summary})

                    if path.startswith("/api/projects/") and path.endswith("/prop"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(body.get("loc_id")).loc_id
                        lcfg = manager.cfg_for(eff_loc_id)
                        comp_name = str(body.get("component") or "").strip()
                        prop_name = str(body.get("property") or "").strip()
                        prop_val = str(body.get("value") or "")
                        if not comp_name or not prop_name:
                            return self._send_json(400, {"ok": False, "error": "请指定 component 与 property"})
                        proj_file = lcfg.resolve_project_file(proj)
                        doc = xs.ProjectDocument.open(proj_file)
                        doc.set_component_prop(comp_name, prop_name, prop_val)
                        outcome = doc.commit(apply=True, backup_root=lcfg.backup_dir, strict=False)
                        save_baseline(lcfg, eff_loc_id, proj)
                        ws = save_workspace(
                            manager.cfg.state_dir,
                            eff_loc_id,
                            proj,
                            source="human",
                            change_summary=f"画布属性微调: {comp_name}.{prop_name} = {prop_val}",
                        )
                        return self._send_json(200, {"ok": True, "outcome": outcome, "workspace": ws, "project_data": fast_project_summary(lcfg, eff_loc_id, proj)})

                    if path == "/api/runs":
                        sess = manager.start_run(body)
                        return self._send_json(201, {"ok": True, "run": sess.detail_dict()})

                    if path.startswith("/api/runs/") and path.endswith("/approve"):
                        run_id = urllib.parse.unquote(path.split("/")[3])
                        out = manager.approve_run(run_id, body)
                        return self._send_json(200 if out.get("ok") else 400, out)

                    if path.startswith("/api/projects/") and path.endswith("/share"):
                        proj = urllib.parse.unquote(path.split("/")[3])
                        eff_loc_id = manager.get_location(body.get("loc_id")).loc_id
                        lcfg = manager.cfg_for(eff_loc_id)
                        ws = load_workspace(manager.cfg.state_dir, eff_loc_id, proj)
                        goal_txt = str(body.get("goal") or ws.get("requirements_text") or "").strip()
                        out_dir = body.get("out_dir") or str(lcfg.state_dir / "shares" / proj)
                        out = export_project_share_bundle(
                            lcfg,
                            proj,
                            out_dir,
                            goal=goal_txt,
                            blueprint={"rationale": ws.get("plan_notes")} if ws.get("plan_notes") else None,
                            review_status=str(body.get("review_status") or ("approved" if ws.get("confirmed") else "pending_human_review")),
                        )
                        try:
                            out["brief_markdown"] = Path(out["brief_path"]).read_text(encoding="utf-8")
                            save_workspace(
                                manager.cfg.state_dir,
                                eff_loc_id,
                                proj,
                                source="human",
                                change_summary=f"导出交付简报与共享包 -> {out['share_dir']}",
                            )
                        except Exception:
                            pass
                        return self._send_json(200, out)

                    return self._send_json(404, {"ok": False, "error": f"not found: {path}"})
                except KeyError as exc:
                    return self._send_json(404, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    return self._send_json(400, {"ok": False, "error": str(exc)})

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                try:
                    if path.startswith("/api/locations/") and path.count("/") == 3:
                        loc_id = urllib.parse.unquote(path.split("/", 3)[3])
                        manager.remove_location(loc_id)
                        return self._send_json(200, {"ok": True, "loc_id": loc_id})
                    return self._send_json(404, {"ok": False, "error": f"not found: {path}"})
                except KeyError as exc:
                    return self._send_json(404, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    return self._send_json(400, {"ok": False, "error": str(exc)})

            def _serve_asset(self, filename: str, ctype: str) -> None:
                target = UI_ASSETS_DIR / filename
                if not target.is_file():
                    return self._send_json(404, {"ok": False, "error": f"missing asset: {filename}"})
                return self._send_bytes(200, ctype, target.read_bytes())

            def _stream_events(self, run_id: str) -> None:
                sess = manager.get_run(run_id)
                if sess is None:
                    return self._send_json(404, {"ok": False, "error": "run not found"})

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                cursor = 0
                try:
                    while True:
                        with sess._cond:
                            while cursor >= len(sess.events) and sess.status == "running":
                                sess._cond.wait(timeout=1.0)
                            batch = list(sess.events[cursor:])
                            cursor += len(batch)
                            done = sess.status != "running" and cursor >= len(sess.events)
                            snapshot = sess.detail_dict() if done else None

                        for ev in batch:
                            chunk = f"event: step\ndata: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                            self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()

                        if done:
                            end_chunk = f"event: finished\ndata: {json.dumps(snapshot, ensure_ascii=False, default=str)}\n\n"
                            self.wfile.write(end_chunk.encode("utf-8"))
                            self.wfile.flush()
                            break
                except (BrokenPipeError, ConnectionResetError):
                    return

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        actual_port = int(self._httpd.server_address[1])
        self.port = actual_port
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="harness-ui-http", daemon=True)
        self._thread.start()
        url = f"http://{self.host}:{actual_port}"
        if open_browser:
            webbrowser.open(url)
        return self.host, actual_port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
