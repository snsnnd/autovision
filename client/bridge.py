"""Local HTTP bridge for AutoVision IPC Edge Client (Zero-Ops Automation Companion)."""

from __future__ import annotations

import json
import base64
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from vision_cli import change_sentinel as sentinel_mod
from vision_cli import daemon as daemon_mod
from vision_cli import history_store
from vision_cli import edge_monitor
from vision_cli import host_client as hc
from vision_cli import plugin_market
from vision_cli import plugins as plugins_mod
from vision_cli import xml_store as xs
from vision_cli.config import RuntimeConfig
from vision_cli.domains import buffer as buffer_dom
from vision_cli.domains import cam as cam_dom
from vision_cli.domains import comm as comm_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import hub as hub_dom
from vision_cli.domains import runtime as runtime_dom
from vision_cli.domains import watch as watch_dom
from vision_cli.errors import CliError, ValidationError, RuntimeFailure
from vision_cli.hub_client import HubClient, load_runner_settings
from vision_cli.envelope import CommandResult
from client import desktop_preferences


def _runtime_version_label() -> str:
    """Read the installed release version from runtime.json/current.txt when frozen."""
    try:
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable).resolve()
            for root in (exe.parent.parent, exe.parent.parent.parent):
                runtime = root / "runtime.json"
                if runtime.is_file():
                    data = json.loads(runtime.read_text(encoding="utf-8"))
                    version = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
                    if version:
                        return f"AutoVision Edge {version}"[:128]
                current = root / "current.txt"
                if current.is_file():
                    version = current.read_text(encoding="utf-8").strip()
                    if version:
                        return f"AutoVision Edge {version}"[:128]
    except Exception:
        pass
    return "AutoVision Edge V7 7.0.0"


def _live_image(cfg, project, key):
    if not project or not key.endswith(".输出图像"):
        raise ValueError("请选择绑定工程的检测器")
    base = edge_monitor.monitor_base(cfg)
    for attempt in range(2):
        edge_monitor.check_project(project, hc.get_attributes(base, [edge_monitor.PROJECT]))
        try:
            image = hc.get_image(base, key, out_fmt="jpg")
        except CliError:
            if hc.nc.is_native_url(base):
                raise
            image = None
        if image and image.raw_bytes:
            edge_monitor.check_project(project, hc.get_attributes(base, [edge_monitor.PROJECT]))
            mime = "png" if image.raw_bytes.startswith(b"\x89PNG") else "jpeg"
            return {"src": f"data:image/{mime};base64," + base64.b64encode(image.raw_bytes).decode()}
        if attempt or hc.nc.is_native_url(base):
            break
        if hc.nc.native_bridge_compatibility(cfg).get("compatible") is False:
            return {"src": "", "message": "当前 WebApi 未返回图像"}
        try:
            base = edge_monitor.monitor_base(cfg, "native")
        except CliError:
            return {"src": "", "message": "当前 WebApi 未返回图像"}
    raise ValueError("当前检测器尚无可用图像")


def _empty_tree_expected(text: str) -> bool:
    # Native can omit WebApi services. Never waive a missing business component.
    comps = xs.top_component_map(text)
    return (
        "组件管理器" in comps
        and not xs.get_list(comps["组件管理器"], "工程界面的组件")
        and all(name.startswith("WebApi服务-") for names in xs.number_owners(text).values() for name in names)
    )


def _edge_preflight(cfg: RuntimeConfig, project: str, *, diagnose: bool) -> dict[str, Any]:
    from vision_cli import win_ui

    if not project:
        raise ValidationError("请先在「本机设置」中绑定工程。")
    if not (cfg.bin_dir / "MVPlatform.exe").is_file():
        raise ValidationError(f"找不到宿主程序：{cfg.bin_dir / 'MVPlatform.exe'}")
    path = cfg.resolve_project_file(project)
    win_ui._check_detector_links(path)
    data = host_dom._host_start_preflight(cfg, project, strict=False)
    text = xs.read_text(path)
    data["allow_empty"] = _empty_tree_expected(text)
    if diagnose:
        report = xs.validate_text(text, strict=True)
        warnings = list(dict.fromkeys([*report.errors, *data["warnings"]]))
        data["warnings_count"] += len(warnings) - len(data["warnings"])
        data["warnings"] = warnings
    return data


def _result_to_payload(res: Any) -> dict[str, Any]:
    if isinstance(res, CommandResult):
        return {"ok": res.returncode == 0, "data": res.data, "error": res.error}
    if hasattr(res, "to_dict"):
        return res.to_dict()
    if isinstance(res, dict):
        return res
    return {"ok": True, "data": res}


def _extract_numeric_metric(record: dict[str, Any]) -> tuple[float, str]:
    """Extract primary numeric metric (cycle_ms / score / value) from a buffer record."""
    for key, unit in (
        ("cycle_ms", "ms"),
        ("duration_ms", "ms"),
        ("infer_ms", "ms"),
        ("elapsed_ms", "ms"),
        ("score", ""),
    ):
        val = record.get(key)
        if isinstance(val, (int, float)):
            return float(val), unit
    metrics = record.get("metrics") or record.get("attrs") or {}
    if isinstance(metrics, dict):
        for k, v in metrics.items():
            if isinstance(v, (int, float)):
                return float(v), str(k)
    return (1.0 if str(record.get("status", "")).upper() == "OK" else 0.0), "state"


def _discover_mvplatform_bins(
    roots: list[Path] | None = None,
    *,
    max_depth: int = 7,
    deadline_seconds: float = 12.0,
    limit: int = 20,
) -> list[Path]:
    """Bounded drive scan for MVPlatform.exe, avoiding system/cache trees."""
    if roots is None:
        if os.name == "nt":
            roots = [Path(f"{letter}:\\") for letter in "CDEFGH"
                     if Path(f"{letter}:\\").is_dir()]
        else:
            roots = [Path("/")]
    skip_dirs = {
        "windows", "program files", "program files (x86)", "$recycle.bin",
        "system volume information", "appdata", "application data", "windowsapps",
        "perflogs", "recovery", "msocache", "onedrivetemp", "node_modules",
        ".git", "site-packages", "venv", ".venv", "__pycache__",
    }
    queue: list[tuple[Path, int]] = [(root, 0) for root in roots]
    found: list[Path] = []
    seen: set[str] = set()
    deadline = time.monotonic() + max(0.2, float(deadline_seconds))
    index = 0
    while index < len(queue) and len(found) < limit and time.monotonic() < deadline:
        current, depth = queue[index]
        index += 1
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= max_depth or entry.name.casefold() in skip_dirs:
                                continue
                            if getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
                                continue
                            queue.append((Path(entry.path), depth + 1))
                        elif entry.is_file(follow_symlinks=False) and entry.name.casefold() == "mvplatform.exe":
                            directory = Path(entry.path).parent
                            key = str(directory).casefold()
                            if key not in seen:
                                seen.add(key)
                                found.append(directory)
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort(key=lambda p: (-len(list(p.glob("Project/*.xml"))), str(p).casefold()))
    return found[:limit]


def _scan_projects(project_dir: Path) -> list[str]:
    if not project_dir.is_dir():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for entry in sorted(project_dir.iterdir(), key=lambda p: p.name.casefold()):
        name = ""
        if entry.is_file() and entry.suffix.lower() in {".mvproj", ".xml", ".proj"}:
            name = entry.stem
        elif entry.is_dir() and not entry.name.startswith("."):
            name = entry.name
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            found.append(name)
    return found


@dataclass
class IPCBridgeState:
    """Persistent bridge state for the AutoVision IPC Edge Companion."""

    dist_dir: Path
    desktop_shell: bool = field(default=False, kw_only=True)
    instance_id: str = field(default="main", kw_only=True)
    instances: dict[str, IPCBridgeState] = field(default_factory=dict, init=False, repr=False)
    _instances_lock: Any = field(default_factory=threading.RLock, init=False, repr=False)
    bin_dir: str = ""
    project_dir: str = ""
    state_dir: str = ""
    locked_project: str = field(
        default_factory=lambda: os.environ.get("AUTOVISION_IPC_PROJECT", "")
    )
    line_name: str = field(
        default_factory=lambda: os.environ.get("AUTOVISION_IPC_LINE", "")
    )
    daemon_port: int = 18790
    hub_server_override: str = ""
    runner_token_override: str = ""
    runner_device_id: str = ""
    runner_identity: dict[str, Any] = field(default_factory=dict)
    runner_server_config: dict[str, Any] = field(default_factory=dict)
    freeze_remote_jobs: bool = False
    runner_autostart: bool = False

    runner_error: str = ""
    runner_running: bool = False
    runner_stop_event: threading.Event | None = None
    runner_thread: threading.Thread | None = None
    runner_recent_jobs: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # Lightweight background sentinel: only watches the bound project XML and
    # its companion script/XML tree every few seconds. No camera/network I/O.
    watch_interval: float = 5.0
    watch_running: bool = False
    watch_error: str = ""
    watch_stop_event: threading.Event | None = None
    watch_thread: threading.Thread | None = None
    watch_state: dict[str, Any] = field(default_factory=dict)
    _watch_lock: threading.Lock = field(default_factory=threading.Lock)
    host_reader: Any = field(default=None, init=False, repr=False)
    _host_reader_key: tuple[str, str] | None = field(default=None, init=False, repr=False)
    _host_reader_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.instance_id == "main":
            self._load_persisted_settings()

    def instance_info(self):
        cfg = self.runtime_cfg()
        return {"id": self.instance_id, "name": self.line_name or cfg.bin_dir.name,
                "bin_dir": str(cfg.bin_dir), "project_dir": str(cfg.project_dir),
                "state_dir": str(cfg.state_dir), "project": self.locked_project,
                "locked_project": self.locked_project, "daemon_port": self.daemon_port}

    def _child(self, key, directory, name, project, port):
        return IPCBridgeState(self.dist_dir, instance_id=key, bin_dir=str(directory),
                              project_dir=str(directory / "Project"),
                              state_dir=str(self.settings_path().parent / "instances" / key),
                              line_name=name, locked_project=project, daemon_port=port)

    def add_instance(self, directory, name, project):
        with self._instances_lock:
            directory = Path(directory.strip().strip('"')).resolve()
            if not (directory / "MVPlatform.exe").is_file():
                raise ValueError("请选择包含 MVPlatform.exe 的目录")
            existing = [self, *self.instances.values()]
            if any(s.runtime_cfg().bin_dir == directory for s in existing):
                raise ValueError("此 MVP 目录已添加")
            reserved = {s.daemon_port for s in existing}
            with socket.socket() as sock:
                for port in range(18791, 19000):
                    if port not in reserved:
                        try:
                            sock.bind(("127.0.0.1", port))
                            break
                        except OSError:
                            continue
                else:
                    raise ValueError("未找到空闲的采集服务端口")
            key = uuid.uuid4().hex
            child = self._child(key, directory, name.strip() or directory.name, "", port)
            child.bind_project(project or child.probe_paths()["suggested_project"])
            self.instances[key] = child
            try:
                self.save_persisted_settings()
            except Exception:
                del self.instances[key]
                raise
            if self.desktop_shell:
                child.start_watch_monitor(interval=self.watch_interval)
            return child.instance_info()

    def bind_project(self, project):
        if project != self.locked_project:
            cfg = self.runtime_cfg()
            if (cfg.state_dir / "edge_monitor/active.json").exists():
                raise ValueError("请先停止该实例的数据监测")
            if project and project not in {p.stem for p in cfg.project_dir.glob("*.xml")}:
                raise ValueError("请选择该目录中的工程")
            self.locked_project = project

    def runtime_cfg(self) -> RuntimeConfig:
        return RuntimeConfig.load(
            bin_dir=self.bin_dir or None,
            project_dir=self.project_dir or None,
            state_dir=self.state_dir or None,
        )

    def settings_path(self) -> Path:
        # Keep the desktop bootstrap file discoverable when the user moves
        # the working directory for snapshots, jobs and daemon state.
        cfg = RuntimeConfig.load() if self.desktop_shell else self.runtime_cfg()
        return cfg.state_dir / "ipc_client.json"

    def is_initialized(self) -> bool:
        return self.settings_path().is_file()

    def _load_persisted_settings(self) -> None:
        try:
            cfg = RuntimeConfig.load()
            p = cfg.state_dir / "ipc_client.json"
            if not p.is_file():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self.bin_dir = str(raw.get("bin_dir") or self.bin_dir)
            self.project_dir = str(raw.get("project_dir") or self.project_dir)
            self.state_dir = str(raw.get("state_dir") or self.state_dir)
            self.locked_project = str(raw.get("locked_project") or self.locked_project)
            self.line_name = str(raw.get("line_name") or self.line_name)
            if isinstance(raw.get("daemon_port"), int) and raw["daemon_port"] > 0:
                self.daemon_port = raw["daemon_port"]
            self.hub_server_override = str(raw.get("hub_server") or "")
            self.runner_token_override = str(raw.get("runner_token") or "")
            self.runner_device_id = str(raw.get("runner_device_id") or "")
            if isinstance(raw.get("runner_identity"), dict):
                self.runner_identity = dict(raw["runner_identity"])
            if isinstance(raw.get("runner_server_config"), dict):
                self.runner_server_config = dict(raw["runner_server_config"])
            self.freeze_remote_jobs = bool(raw.get("freeze_remote_jobs", False))
            self.runner_autostart = raw.get("runner_autostart") is True
            for item in raw.get("instances", []):
                key = uuid.UUID(item["id"]).hex
                self.instances[key] = self._child(key, Path(item["bin_dir"]), item["name"],
                                                  item["project"], int(item["daemon_port"]))
        except Exception:
            pass

    def save_persisted_settings(self) -> Path:
        with self._instances_lock:
            return self._save_settings()

    def _save_settings(self) -> Path:
        p = self.settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "instances": [s.instance_info() for s in self.instances.values()],
            "bin_dir": self.bin_dir,
            "project_dir": self.project_dir,
            "state_dir": self.state_dir,
            "locked_project": self.locked_project,
            "line_name": self.line_name,
            "daemon_port": self.daemon_port,
            "hub_server": self.hub_server_override,
            "runner_token": self.runner_token_override,
            "runner_device_id": self.runner_device_id,
            "runner_identity": self.runner_identity,
            "runner_server_config": self.runner_server_config,
            "freeze_remote_jobs": self.freeze_remote_jobs,
            "runner_autostart": self.runner_autostart,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return p

    def probe_paths(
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
        projects = _scan_projects(cfg.project_dir)
        # The general picker includes companion directories. Only XML files
        # can establish an unambiguous automatic MVP binding.
        candidates = {
            name.casefold(): name for name in projects
            if (cfg.project_dir / f"{name}.xml").is_file()
        }
        suggested = next(iter(candidates.values())) if len(candidates) == 1 else ""
        if len(candidates) > 1 and cfg.cfg_path.is_file():
            from vision_cli.win_ui import cfg_values

            try:
                start = cfg_values(cfg.cfg_path).get("StartProject", "").strip()
                suggested = candidates.get(Path(start).stem.casefold(), "")
            except (OSError, UnicodeError, CliError):
                pass
        return {
            "suggested_project": suggested,
            "bin_dir": str(cfg.bin_dir),
            "project_dir": str(cfg.project_dir),
            "state_dir": str(cfg.state_dir),
            "exe_exists": cfg.exe_path.is_file(),
            "cfg_exists": cfg.cfg_path.is_file(),
            "project_dir_exists": cfg.project_dir.is_dir(),
            "state_dir_exists": cfg.state_dir.is_dir(),
            "detected_projects": projects,
        }

    def daemon_status(self) -> dict[str, Any]:
        cfg = self.runtime_cfg()
        try:
            running = daemon_mod.connect_running_daemon(cfg)
            if running:
                running, _ = running
                return {
                    "running": True,
                    "port": running.get("port") or self.daemon_port,
                    "pid": running.get("pid"),
                    "url": running.get("url") or f"http://127.0.0.1:{running.get('port', self.daemon_port)}",
                }
            meta = daemon_mod.read_daemon_state(cfg)
            if meta and meta.get("pid") and daemon_mod.is_pid_alive(int(meta["pid"])):
                raise RuntimeError("进程仍在，健康检查无响应")
            if not meta and daemon_mod.daemon_state_path(cfg).is_file():
                raise RuntimeError("状态文件不可读")
        except Exception as exc:
            return {"running": None, "error": str(exc), "port": self.daemon_port, "pid": None, "url": ""}
        return {"running": False, "port": self.daemon_port, "pid": None, "url": ""}

    def locked_context(self, dstat: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self.runtime_cfg()
        hub_server, token = self.runner_credentials(cfg)
        runner_configured = bool(token)
        dstat = dstat or self.daemon_status()
        paths = self.probe_paths()
        return {
            "project": self.locked_project,
            "line_name": self.line_name or "未命名工位（请在「本机设置」配置）",
            "mode": "ipc_zero_ops",
            "hub_server": hub_server,
            "runner_configured": runner_configured,
            "runner_device_id": self.runner_device_id,
            "runner_identity": dict(self.runner_identity),
            "runner_server_config": dict(self.runner_server_config),
            "runner_autostart": self.runner_autostart,
            "daemon_running": dstat["running"],
            "daemon_error": dstat.get("error", ""),
            "daemon_port": int(dstat["port"]),
            "daemon_pid": dstat["pid"],
            "runner_running": self.runner_running,
            "runner_error": self.runner_error,
            "freeze_remote_jobs": self.freeze_remote_jobs,
            "first_run": not self.is_initialized(),
            "desktop": desktop_preferences.load() if self.desktop_shell else None,
            "settings_file": str(self.settings_path()),
            "paths": paths,
        }

    def runner_credentials(self, cfg: RuntimeConfig) -> tuple[str, str]:
        settings = load_runner_settings(cfg)
        server = (self.hub_server_override or settings.server_url or "").rstrip("/")
        token = self.runner_token_override
        if server == (settings.server_url or "").rstrip("/"):
            token = token or settings.token
        return server, token or ""

    def _ensure_runner_device_id(self, cfg: RuntimeConfig) -> str:
        if not self.runner_device_id:
            self.runner_device_id = load_runner_settings(cfg).device_id or str(uuid.uuid4())
            if self.is_initialized():
                self.save_persisted_settings()
        return self.runner_device_id

    def _on_runner_state(self, info: dict[str, Any]) -> None:
        changed = False
        with self._lock:
            runner = info.get("runner")
            if isinstance(runner, dict):
                clean = {k: v for k, v in runner.items() if k != "access_token"}
                if clean != self.runner_identity:
                    self.runner_identity = clean
                    changed = True
                name = str(clean.get("name") or "").strip()
                if name and self.line_name != name:
                    self.line_name = name
                    changed = True
            config = info.get("config")
            if isinstance(config, dict) and config != self.runner_server_config:
                self.runner_server_config = dict(config)
                changed = True
        if changed and self.is_initialized():
            self.save_persisted_settings()

    def hub_market_client(self, cfg: RuntimeConfig, *, timeout: float = 30.0) -> HubClient:
        server, token = self.runner_credentials(cfg)
        if not server or not token:
            raise RuntimeFailure(
                "尚未绑定 Hub Runner，请先在「本机设置」完成 Hub 激活后再使用插件市场。",
                code="HUB_NOT_CONFIGURED",
            )
        device_id = self._ensure_runner_device_id(cfg)
        return HubClient(server, token=token, timeout=timeout, runner_device_id=device_id)

    def activate_runner(self, *, hub_server: str, activation_code: str,
                        runner_autostart: bool | None = None) -> dict[str, Any]:
        base = str(hub_server or "").strip().rstrip("/")
        code = str(activation_code or "").strip()
        if not base or not code:
            raise ValueError("请填写 Hub 地址和一次性设备激活码。")
        was_running = bool(self.runner_running)
        if was_running and not self.pause_runner_for_reload():
            raise ValueError("Runner 正在执行任务，已请求停止；请等待任务结束后再激活设备。")
        cfg = self.runtime_cfg()
        device_id = self._ensure_runner_device_id(cfg)
        try:
            activated = HubClient(base, timeout=15).activate_runner(code, device_id=device_id)
        except CliError as exc:
            code_name = str(getattr(exc, "code", ""))
            if "ACTIVATION_INVALID" in code_name or "401" in code_name:
                raise ValueError("激活码无效、已使用或已过期，请管理员重新生成。") from exc
            if "DEVICE_ALREADY_BOUND" in code_name:
                raise ValueError("本机设备标识已绑定其他 Runner，请管理员重新签发该节点激活码。") from exc
            raise ValueError(str(exc)) from exc
        token = str(activated.get("access_token") or "").strip()
        if not token.startswith("hub_runner_"):
            raise ValueError("Hub 未返回有效的设备凭证。")
        identity = {k: v for k, v in activated.items() if k not in ("access_token", "activation_code")}
        with self._lock:
            self.hub_server_override = base
            self.runner_token_override = token
            self.runner_device_id = device_id
            self.runner_identity = identity
            self.runner_server_config = {}
            if identity.get("name"):
                self.line_name = str(identity["name"])
            if runner_autostart is not None:
                self.runner_autostart = bool(runner_autostart)
            self.runner_error = ""
            self.save_persisted_settings()
        should_start = (was_running or self.runner_autostart) and not self.freeze_remote_jobs
        restarted = bool(self.start_runner().get("running")) if should_start else False
        return {
            "server": base,
            "device_id": device_id,
            "runner": identity,
            "line_name": self.line_name,
            "runner_restarted": restarted,
            "runner_running": bool(self.runner_running),
            "runner_autostart": self.runner_autostart,
        }

    def start_runner(self) -> dict[str, Any]:
        with self._lock:
            if self.freeze_remote_jobs:
                return {"running": False, "error": "当前处于产线生产冻结状态，已禁止启动远端 Runner 接单。"}
            if self.runner_running or (self.runner_thread and self.runner_thread.is_alive()):
                return {"running": True, "message": "Runner 已在运行中"}
            cfg = self.runtime_cfg()
            server, token = self.runner_credentials(cfg)
            if not server or not token:
                return {
                    "running": False,
                    "error": "尚未配置 Hub 服务器或 Runner 绑定凭证，请先在「本机设置」中完成绑定。",
                }
            device_id = self._ensure_runner_device_id(cfg)
            if self.is_initialized():
                self.save_persisted_settings()
            stop_evt = threading.Event()
            self.runner_stop_event = stop_evt
            self.runner_error = ""
            self.runner_running = True

            def _on_job_done(info: dict[str, Any]) -> None:
                with self._lock:
                    self.runner_recent_jobs.insert(
                        0,
                        {
                            "job_id": info.get("job_id") or info.get("id") or "job",
                            "instance_id": info.get("instance_id") or "main",
                            "instance_name": info.get("instance_name") or "",
                            "kind": info.get("kind") or "runner_job",
                            "status": info.get("state") or info.get("status") or "unknown",
                            "duration_s": info.get("duration_s"),
                            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        },
                    )
                    self.runner_recent_jobs = self.runner_recent_jobs[:50]

            def _worker() -> None:
                error = ""
                try:
                    from vision_cli import hub_runner

                    hub_runner.run_loop(
                        cfg,
                        server=server,
                        runner_token=token,
                        runner_device_id=device_id,
                        client_version=_runtime_version_label(),
                        stop_event=stop_evt,
                        on_job_done=_on_job_done,
                        on_state=self._on_runner_state,
                    )
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}".replace(token, "****")[:500]
                finally:
                    with self._lock:
                        self.runner_error = error
                        self.runner_running = False

            t = threading.Thread(target=_worker, name="ipc-hub-runner", daemon=True)
            self.runner_thread = t
            t.start()
            return {"running": True, "message": "Hub Runner 接单代理已启动"}

    def stop_runner(self) -> dict[str, Any]:
        with self._lock:
            if self.runner_autostart:
                self.runner_autostart = False
                self.save_persisted_settings()
            if self.runner_stop_event is not None:
                self.runner_stop_event.set()
            self.runner_running = False
            return {"running": False, "message": "已停止 Hub Runner 接单"}

    def _live_host_reader(self) -> host_dom.HostLiveReader:
        cfg = self.runtime_cfg()
        exe = edge_monitor.running_host_exe(cfg)
        key = (str(exe), str(cfg.project_dir))
        with self._host_reader_lock:
            reader = self.host_reader
            if not isinstance(reader, host_dom.HostLiveReader) or self._host_reader_key != key:
                if isinstance(reader, host_dom.HostLiveReader):
                    reader.close()
                reader = host_dom.HostLiveReader(cfg, target="mvp" if exe == cfg.exe_path else "console")
                self.host_reader = reader
                self._host_reader_key = key
            return reader

    def host_state_live(self) -> dict[str, Any]:
        reader = self._live_host_reader()
        reader.lock.acquire()
        try:
            snapshot = reader.snapshot()
            snapshot["detectors"] = [name for name in reader.last_components if "检测器" in name]
            return snapshot
        finally:
            reader.lock.release()

    def host_verify_live(self, project: str | None = None, *, allow_empty: bool = False) -> dict[str, Any]:
        reader = self._live_host_reader()
        # HostLiveReader.verify acquires no lock; serialize against snapshot callers.
        reader.lock.acquire()
        try:
            return reader.verify(project, allow_empty=allow_empty)
        finally:
            reader.lock.release()

    def watch_monitor_status(self) -> dict[str, Any]:
        """Snapshot of the lightweight background sentinel state."""
        with self._watch_lock:
            thread = self.watch_thread
            alive = bool(thread and thread.is_alive())
            state = dict(self.watch_state)
            return {
                "running": alive,
                "interval": round(float(self.watch_interval), 2),
                "project": state.get("project") or self.locked_project,
                "initialized": bool(state.get("initialized")),
                "scan_count": int(state.get("scan_count") or 0),
                "last_scan": state.get("last_scan"),
                "last_event_at": state.get("last_event_at"),
                "last_event_id": state.get("last_event_id"),
                "last_changed_files": list(state.get("last_changed_files") or []),
                "error": self.watch_error,
            }

    def start_watch_monitor(self, interval: float | None = None) -> dict[str, Any]:
        """Start the lightweight background sentinel (idempotent)."""
        with self._watch_lock:
            if self.watch_thread is None or not self.watch_thread.is_alive():
                if interval is not None:
                    self.watch_interval = max(0.05, float(interval))
                self.watch_interval = max(0.05, float(self.watch_interval))
                stop_evt = threading.Event()
                self.watch_stop_event = stop_evt
                self.watch_running = True
                self.watch_error = ""
                self.watch_state = {
                    "project": self.locked_project,
                    "initialized": False,
                    "scan_count": 0,
                    "last_scan": None,
                    "last_event_at": None,
                    "last_event_id": None,
                    "last_changed_files": [],
                }
                thread = threading.Thread(
                    target=self._watch_worker,
                    args=(stop_evt,),
                    name="ipc-sentinel-watch",
                    daemon=True,
                )
                self.watch_thread = thread
                thread.start()
        return self.watch_monitor_status()

    def stop_watch_monitor(self, timeout: float = 2.0) -> None:
        for child in list(self.instances.values()):
            child.stop_watch_monitor(timeout)
            if child.host_reader:
                child.host_reader.close()
        with self._watch_lock:
            stop_evt = self.watch_stop_event
            thread = self.watch_thread
        if stop_evt is not None:
            stop_evt.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))
        with self._watch_lock:
            if not (thread and thread.is_alive()):
                self.watch_running = False

    def _watch_worker(self, stop_evt: threading.Event) -> None:
        while not stop_evt.is_set():
            with self._lock:
                project = self.locked_project.strip()
            if not project or not self.is_initialized():
                with self._watch_lock:
                    self.watch_state = {
                        **self.watch_state,
                        "project": project,
                        "initialized": False,
                    }
                if stop_evt.wait(min(2.0, max(0.05, self.watch_interval))):
                    break
                continue
            cfg = self.runtime_cfg()
            delay = self.watch_interval
            try:
                result = sentinel_mod.scan_once(
                    cfg,
                    project,
                    grace_seconds=max(10.0, self.watch_interval * 2),
                )
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"[:300]
                with self._watch_lock:
                    self.watch_error = message
                delay = min(30.0, max(5.0, self.watch_interval * 2))
            else:
                now_text = time.strftime("%Y-%m-%d %H:%M:%S")
                with self._watch_lock:
                    state = dict(self.watch_state)
                    if state.get("project") not in ("", project):
                        state.update({
                            "scan_count": 0,
                            "last_scan": None,
                            "last_event_at": None,
                            "last_event_id": None,
                            "last_changed_files": [],
                        })
                    state["project"] = result.get("project") or project
                    state["initialized"] = True
                    state["scan_count"] = int(state.get("scan_count") or 0) + 1
                    state["last_scan"] = result.get("last_scan") or now_text
                    if result.get("event_id"):
                        state["last_event_at"] = now_text
                        state["last_event_id"] = result.get("event_id")
                        state["last_changed_files"] = list(result.get("changed_files") or [])
                    self.watch_state = state
                    self.watch_error = ""
            if stop_evt.wait(max(0.05, float(delay))):
                break
        with self._watch_lock:
            self.watch_running = False

    def pause_runner_for_reload(self, timeout: float = 3.0) -> bool:
        """Ask an idle Runner loop to exit so settings can be applied and restarted."""
        with self._lock:
            stop_evt = self.runner_stop_event
            thread = self.runner_thread
        if stop_evt is not None:
            stop_evt.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.2, float(timeout)))
            if thread.is_alive():
                return False
        with self._lock:
            if self.runner_thread is thread:
                self.runner_thread = None
                self.runner_stop_event = None
                self.runner_running = False
        return True

    def waveform_series(self, limit: int = 240) -> dict[str, Any]:
        """Build real chronological waveform points from RingBufferStore (with image refs)."""
        cfg = self.runtime_cfg()
        points: list[dict[str, Any]] = []
        unit = "ms"
        if self.locked_project:
            try:
                res = buffer_dom.buffer_list(
                    cfg, self.locked_project, limit=limit, oldest=False
                )
                if res.returncode or not isinstance((res.data or {}).get("records"), list):
                    raise RuntimeError(res.error or "缓冲区返回格式错误")
                for idx, rec in enumerate(reversed(res.data["records"])):
                    val, u = _extract_numeric_metric(rec)
                    if idx == 0:
                        unit = u
                    img_path = (
                        rec.get("image_path")
                        or rec.get("path")
                        or rec.get("file_path")
                        or ""
                    )
                    points.append(
                        {
                            "index": idx,
                            "capture_id": rec.get("capture_id") or f"pt_{idx}",
                            "ts": rec.get("captured_iso") or rec.get("ts") or "",
                            "value": round(val, 3),
                            "unit": u,
                            "status": str(rec.get("status") or "UNKNOWN").upper(),
                            "camera_id": rec.get("camera_id") or "-",
                            "seq": rec.get("source_sequence"),
                            "pinned": bool(rec.get("pinned")),
                            "image_path": str(img_path),
                        }
                    )
            except Exception as exc:
                raise RuntimeError(f"波形读取失败：{exc}") from exc
        return {
            "project": self.locked_project,
            "unit": unit,
            "count": len(points),
            "points": points,
        }

    def is_allowed_media_path(self, raw_path: str) -> Path | None:
        if not raw_path:
            return None
        try:
            target = Path(raw_path).resolve()
            if target.suffix.lower() not in {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif", ".tif", ".tiff"} or not target.is_file():
                return None
            cfg = self.runtime_cfg()
            allowed_roots = [cfg.state_dir.resolve(), cfg.project_dir.resolve(), cfg.bin_dir.resolve()]
            if any(target.is_relative_to(r) for r in allowed_roots):
                return target
        except Exception:
            return None
        return None


    def _find_repo_tools_dir(self) -> Path:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parents[1] / "bootstrap"
        candidates = [
            self.dist_dir.parent.parent / "tools",
            Path(__file__).resolve().parents[1] / "tools",
            self.dist_dir.parent / "bootstrap",
        ]
        for c in candidates:
            if c.is_dir():
                return c
        return Path(__file__).resolve().parents[1] / "tools"

    def bootstrap_status(self) -> dict[str, Any]:
        tools_dir = self._find_repo_tools_dir()
        ssh_script = tools_dir / "ssh_bootstrap.ps1"
        install_script = tools_dir / "install_client.ps1"
        offline_dir = tools_dir / "offline_assets"
        offline_files = (
            [f.name for f in sorted(offline_dir.iterdir()) if f.is_file() and f.name.lower() != "readme.md"]
            if offline_dir.is_dir()
            else []
        )

        ssh_client_ok = bool(shutil.which("ssh"))
        ssh_port_open = False
        try:
            with socket.create_connection(("127.0.0.1", 22), timeout=0.35):
                ssh_port_open = True
        except Exception:
            ssh_port_open = False

        paths = self.probe_paths()
        dstat = self.daemon_status()
        return {
            "platform": sys.platform,
            "ssh_client_available": ssh_client_ok,
            "sshd_port_22_open": ssh_port_open,
            "mvplatform_ready": bool(paths["exe_exists"]),
            "daemon_running": dstat["running"],
            "daemon_error": dstat.get("error", ""),
            "install_script_exists": install_script.is_file(),
            "ssh_script_exists": ssh_script.is_file(),
            "offline_assets": offline_files,
            "offline_ready": len(offline_files) > 0,
            "ssh_ca": self.ssh_ca_status(),
        }

    def auto_discover_mvplatform(self) -> dict[str, Any]:
        cfg = self.runtime_cfg()
        if cfg.exe_path.is_file():
            return {
                "found": True,
                "bin_dir": str(cfg.bin_dir),
                "project_dir": str(cfg.project_dir),
                "detected_projects": _scan_projects(cfg.project_dir),
            }
        candidates = [
            Path(r"C:\MVPlatform\Bin"),
            Path(r"D:\MVPlatform\Bin"),
            Path(r"E:\MVPlatform\Bin"),
            Path(r"C:\Program Files\MVPlatform\Bin"),
            Path(r"D:\Program Files\MVPlatform\Bin"),
        ]
        for c in candidates:
            if (c / "MVPlatform.exe").is_file():
                proj = c / "Project"
                return {
                    "found": True,
                    "bin_dir": str(c),
                    "project_dir": str(proj),
                    "detected_projects": _scan_projects(proj),
                }
        discovered = _discover_mvplatform_bins()
        if discovered:
            return {
                "found": True,
                "bin_dir": str(discovered[0]),
                "project_dir": str(discovered[0] / "Project"),
                "detected_projects": _scan_projects(discovered[0] / "Project"),
            }
        return {"found": False, "message": "未在常见盘符 (C:/D:/E:) 自动发现 MVPlatform.exe，请手动填写路径。"}

    def run_bootstrap(
        self,
        *,
        apply: bool = False,
        install_ssh_server: bool = True,
        register_daemon: bool = True,
        ssh_port: int = 22,
    ) -> dict[str, Any]:
        tools_dir = self._find_repo_tools_dir()
        install_script = tools_dir / "install_client.ps1"
        if not install_script.is_file():
            return {"ok": False, "error": f"未找到装机脚本：{install_script}"}

        dist_root = tools_dir.parent if tools_dir.name == "bootstrap" else tools_dir.parent / "dist"
        source_dir = dist_root / "vcli_onedir"
        ps_exe = (shutil.which("powershell.exe") or shutil.which("pwsh")) if sys.platform == "win32" else None
        args = [
            ps_exe or "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(install_script),
            "-Apply" if apply else "-Preview",
            "-SourceDir",
            str(source_dir),
            "-SshPort",
            str(int(ssh_port)),
        ]
        if install_ssh_server:
            args.append("-InstallSshServer")
        else:
            args.append("-SkipSshBootstrap")
        if not register_daemon:
            args.append("-SkipDaemonAutostart")
        if self.bin_dir:
            args.extend(["-BinDir", self.bin_dir])
        if self.project_dir:
            args.extend(["-ProjectDir", self.project_dir])
        if self.state_dir:
            args.extend(["-StateDir", self.state_dir])

        if not ps_exe or not (source_dir / "vcli.exe").is_file():
            reason = "需要 Windows PowerShell" if not ps_exe else f"缺少 {source_dir / 'vcli.exe'}"
            if apply:
                return {"ok": False, "error": reason}
            return {
                "ok": True,
                "simulated": True,
                "command": subprocess.list2cmdline(args),
                "message": f"{reason}，仅生成命令预览。",
            }
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        parsed_out: Any = proc.stdout.strip()
        try:
            parsed_out = json.loads(parsed_out)
        except Exception:
            pass
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "command": subprocess.list2cmdline(args),
            "output": parsed_out,
            "stderr": proc.stderr.strip(),
        }

    def ssh_ca_status(self) -> dict[str, Any]:
        """Inspect whether Windows/Linux OpenSSH trusts the Hub SSH CA."""
        tools_dir = self._find_repo_tools_dir()
        ca_script = tools_dir / "ssh-bootstrap" / "bootstrap-windows.ps1"
        if sys.platform == "win32":
            ssh_dir = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "ssh"
        else:
            ssh_dir = Path("/etc/ssh")
        ca_file = ssh_dir / "hub_ca.pub"
        principals_file = ssh_dir / "hub_principals"
        sshd_cfg = ssh_dir / "sshd_config"

        ca_file_exists = ca_file.is_file()
        ca_key_preview = ""
        if ca_file_exists:
            try:
                first_line = ca_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
                ca_key_preview = (first_line[:46] + "...") if len(first_line) > 46 else first_line
            except Exception:
                pass

        principal = "vision"
        if principals_file.is_file():
            try:
                lines = [ln.strip() for ln in principals_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                if lines:
                    principal = lines[0]
            except Exception:
                pass

        sshd_configured = False
        if sshd_cfg.is_file():
            try:
                cfg_text = sshd_cfg.read_text(encoding="utf-8", errors="replace")
                sshd_configured = "TrustedUserCAKeys" in cfg_text and "hub_ca.pub" in cfg_text
            except Exception:
                pass

        return {
            "trusted": bool(ca_file_exists and sshd_configured),
            "ca_file_exists": ca_file_exists,
            "ca_file_path": str(ca_file),
            "ca_key_preview": ca_key_preview,
            "principal": principal,
            "sshd_configured": sshd_configured,
            "script_exists": ca_script.is_file(),
            "script_path": str(ca_script),
        }

    def fetch_hub_ssh_ca(self, hub_server: str = "") -> dict[str, Any]:
        """Fetch the Hub SSH CA through the bound Runner device credential."""
        cfg = self.runtime_cfg()
        server, token = self.runner_credentials(cfg)
        base = (hub_server or server).strip().rstrip("/")
        if not base:
            return {"ok": False, "error": "请先填写 Hub 服务器地址，或直接粘贴 SSH CA 公钥。"}
        if not token:
            return {"ok": False, "error": "请先保存 Runner 设备令牌或完成激活码绑定，再拉取 SSH CA 公钥。"}
        device_id = self._ensure_runner_device_id(cfg)
        try:
            info = HubClient(base, token=token, timeout=8, runner_device_id=device_id).get_runner_ssh_ca()
        except CliError as exc:
            details = getattr(exc, "details", None) or {}
            status = details.get("http_status")
            if status in (401, 403):
                return {"ok": False, "error": "Hub 拒绝读取 SSH CA 公钥：设备令牌无效或设备标识不匹配，请重新绑定。"}
            if status == 503:
                return {"ok": False, "error": "Hub 未配置 SSH CA 密钥，无法拉取公钥。"}
            return {"ok": False, "error": f"无法从 Hub 读取 SSH CA 公钥：{exc}"}
        key = str(info.get("public_key") or "").strip()
        if not key:
            return {"ok": False, "error": "Hub 返回的 SSH CA 公钥为空。"}
        return {
            "ok": True,
            "ca_public_key": key,
            "fingerprint": str(info.get("fingerprint") or ""),
            "source": f"{base}/api/v1/runner/ssh-ca",
        }

    def configure_ssh_ca(
        self,
        *,
        ca_public_key: str,
        principal: str = "vision",
        port: int = 22,
        dry_run: bool = False,
        install_openssh: bool = False,
    ) -> dict[str, Any]:
        """Run tools/ssh-bootstrap/bootstrap-windows.ps1 to trust Hub SSH CA."""
        key_text = ca_public_key.strip()
        if not key_text:
            return {"ok": False, "error": "请提供 Hub SSH CA 公钥（如 ssh-ed25519 AAAA...）。"}
        if "-cert-v01@openssh.com" in key_text:
            return {"ok": False, "error": "请填入 Hub SSH CA 公钥，而不是用户证书（-cert-v01）。"}
        if not key_text.startswith(("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")) and not Path(key_text).is_file():
            return {"ok": False, "error": "CA 公钥格式无效，需以 ssh-ed25519 / ssh-rsa / ecdsa-sha2- 开头或为本机文件路径。"}

        tools_dir = self._find_repo_tools_dir()
        ca_script = tools_dir / "ssh-bootstrap" / "bootstrap-windows.ps1"
        if not ca_script.is_file():
            return {"ok": False, "error": f"未找到 SSH CA 信任脚本：{ca_script}"}

        ps_exe = (shutil.which("powershell.exe") or shutil.which("pwsh")) if sys.platform == "win32" else None
        args = [
            ps_exe or "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ca_script),
            "-CaPublicKey",
            key_text,
            "-Principal",
            (principal.strip() or "vision"),
            "-Port",
            str(int(port or 22)),
        ]
        if dry_run:
            args.append("-DryRun")
        if install_openssh:
            args.append("-Install")

        if not ps_exe:
            if not dry_run:
                return {"ok": False, "error": "应用 SSH CA 配置需要 Windows PowerShell。"}
            return {
                "ok": True,
                "simulated": True,
                "command": " ".join(args),
                "message": "当前非 Windows 环境，已校验 CA 公钥并生成可直接执行的 PowerShell 信任指令。",
                "ssh_ca": self.ssh_ca_status(),
            }

        try:
            proc = subprocess.run(
                args, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "SSH CA 脚本执行超时，结果未确认。请刷新本机状态后再操作。"}
        error = ""
        if proc.returncode:
            detail = (proc.stderr.strip() or proc.stdout.strip()).split("[ssh-bootstrap] ERROR:")[-1].strip()
            if "elevated PowerShell" in detail:
                error = "写入 SSH CA 信任需要管理员权限。请由本机管理员执行信任脚本。仅使用 Runner 时可以跳过。"
            elif "OpenSSH.Server is not installed" in detail:
                error = "未检测到 OpenSSH Server。请先确认本机已安装 sshd 服务。"
            else:
                error = f"SSH CA 脚本退出码 {proc.returncode}：{detail or '未返回错误详情'}"
        return {
            "ok": proc.returncode == 0,
            "error": error,
            "returncode": proc.returncode,
            "command": " ".join(args),
            "output": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "ssh_ca": self.ssh_ca_status(),
        }

def make_handler(state: IPCBridgeState) -> type[BaseHTTPRequestHandler]:
    root = state

    class IPCBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_one_request(self):
            token = hc.edge_request.set(True)
            try:
                super().handle_one_request()
            finally:
                hc.edge_request.reset(token)

        def _instance(self, parsed):
            key = parse_qs(parsed.query, keep_blank_values=True).get("instance", ["main"])[0]
            if key == "main":
                return root
            child = root.instances.get(key)
            if child is None:
                self.close_connection = True
                self._send_json(404, {"ok": False, "error": "实例不存在，请返回主实例"})
            return child

        def _context(self, state, dstat=None):
            data = state.locked_context(dstat)
            if state is not root:
                data.update(first_run=False, runner_running=root.runner_running,
                            runner_configured=bool(root.runner_credentials(root.runtime_cfg())[1]),
                            freeze_remote_jobs=root.freeze_remote_jobs, runner_error=root.runner_error,
                            desktop=desktop_preferences.load() if root.desktop_shell else None)
            with root._instances_lock:
                data.update(instance_id=state.instance_id,
                            instances=[s.instance_info() for s in [root, *root.instances.values()]])
            return data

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
            if not body:
                return {}
            return json.loads(body.decode("utf-8"))

        def _serve_static(self, raw_path: str) -> None:
            rel = raw_path.lstrip("/") or "index.html"
            candidate = (state.dist_dir / rel).resolve()
            dist_root = state.dist_dir.resolve()
            if not candidate.is_relative_to(dist_root) or not candidate.is_file():
                candidate = dist_root / "index.html"
            if not candidate.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Frontend dist not built"})
                return
            mime, _ = mimetypes.guess_type(str(candidate))
            data = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _local_request(self) -> bool:
            host = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") == host and self.headers.get("Origin") in (None, f"http://{host}"):
                return True
            self.close_connection = True
            self._send_json(403, {"ok": False, "error": "仅接受本机客户端请求"})
            return False

        def do_GET(self) -> None:
            if not self._local_request():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            state = self._instance(parsed)
            if state is None:
                return
            cfg = state.runtime_cfg()

            try:
                if path == "/api/ipc/context":
                    self._send_json(200, {"ok": True, "data": self._context(state)})
                    return
                if path == "/api/ipc/instances/discover":
                    known = {s.runtime_cfg().bin_dir for s in [root, *root.instances.values()]}
                    self._send_json(200, {"ok": True, "data": [
                        str(p) for p in _discover_mvplatform_bins() if p.resolve() not in known]})
                    return

                if path.startswith("/api/ipc/monitor/"):
                    project = state.locked_project
                    if qs.get("project", [project])[0] != project:
                        raise ValueError("绑定工程已切换")
                    if path.endswith("/config"):
                        data = edge_monitor.load_config(cfg, project)
                    elif path.endswith("/schema"):
                        component = qs.get("component", [""])[0] if "host" in qs else None
                        data = edge_monitor.schema(cfg, project, component)
                    elif path.endswith("/rows"):
                        data = edge_monitor.read_rows(cfg, project, after=int(qs.get("after", ["0"])[0]),
                                                      before=int(qs.get("before", ["0"])[0]))
                    elif path.endswith("/status"):
                        data = daemon_mod.daemon_http_call(cfg, "/v1/edge-monitor", timeout=3)
                    else:
                        self._send_json(404, {"ok": False, "error": "未知监测接口"})
                        return
                    self._send_json(200, {"ok": True, "data": data})
                    return

                # Media file server (restricted to local state/project/bin dirs)
                if path == "/api/ipc/media":
                    raw_p = qs.get("path", [""])[0]
                    target = state.is_allowed_media_path(raw_p)
                    if not target:
                        self._send_json(404, {"ok": False, "error": "图像文件不存在或不在允许目录内"})
                        return
                    mime, _ = mimetypes.guess_type(str(target))
                    data = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                # 1. Dashboard: Host state, Logs, Waveform
                if path == "/api/ipc/host/state":
                    self._send_json(200, {"ok": True, "data": state.host_state_live(), "error": None})
                    return
                if path == "/api/ipc/host/logs":
                    tail = max(1, min(500, int(qs.get("tail", ["40"])[0])))
                    errors_only = qs.get("errors_only", ["0"])[0] == "1"
                    include_noise = qs.get("include_noise", ["0"])[0] == "1"
                    res = host_dom.host_logs(
                        cfg, tail=tail, errors_only=errors_only, include_noise=include_noise,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/waveform":
                    limit = int(qs.get("limit", ["240"])[0])
                    self._send_json(200, {"ok": True, "data": state.waveform_series(limit=limit)})
                    return

                # 2. Sentinel, Change History & Checkpoints
                if path == "/api/ipc/watch/status":
                    auto_watch = state.watch_monitor_status()
                    if not state.locked_project:
                        self._send_json(200, {"ok": True, "data": {
                            "initialized": False, "recent_events": [], "unconfigured": True,
                            "auto_watch": auto_watch,
                        }})
                        return
                    limit = int(qs.get("limit", ["50"])[0])
                    res = watch_dom.watch_status(cfg, project=state.locked_project, recent_limit=limit)
                    payload = _result_to_payload(res)
                    if isinstance(payload.get("data"), dict):
                        payload["data"]["auto_watch"] = auto_watch
                    self._send_json(200, payload)
                    return
                if path == "/api/ipc/history":
                    limit = int(qs.get("limit", ["40"])[0])
                    events = history_store.query_events(cfg, limit=limit)
                    self._send_json(200, {"ok": True, "data": {"events": events}})
                    return
                if path == "/api/ipc/checkpoints":
                    res = runtime_dom.attr_checkpoint_list(
                        cfg, project=state.locked_project or None, limit=30
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # 3. Hardware & Comm Check
                if path == "/api/ipc/cam/scan":
                    res = cam_dom.cam_scan(cfg)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/nic/list":
                    res = cam_dom.nic_list(cfg)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/comm/serial-list":
                    res = comm_dom.serial_list(cfg)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/plugins":
                    self._send_json(200, {"ok": True, "data": plugins_mod.list_plugins(cfg)})
                    return
                if path == "/api/ipc/plugins/history":
                    try:
                        limit = int(qs.get("limit", ["50"])[0])
                    except ValueError:
                        limit = 50
                    action_filter = qs.get("action", [""])[0].strip() or None
                    runs = plugins_mod.list_plugin_runs(cfg, limit=limit, action_id=action_filter)
                    self._send_json(200, {"ok": True, "data": {"runs": runs}})
                    return
                if path == "/api/ipc/plugins/market":
                    try:
                        limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
                    except ValueError:
                        limit = 50
                    client = state.hub_market_client(cfg)
                    page = client.list_runner_plugins(
                        query=qs.get("q", [""])[0].strip() or None,
                        category=qs.get("category", [""])[0].strip() or None,
                        limit=limit,
                        cursor=qs.get("cursor", [""])[0].strip() or None,
                    )
                    installed = {
                        str(item.get("id")): item
                        for item in (plugins_mod.plugin_inventory(cfg).get("plugins") or [])
                        if isinstance(item, dict) and item.get("id")
                    }
                    self._send_json(200, {"ok": True, "data": {
                        **page,
                        "hub_server": client.server_url,
                        "installed": installed,
                    }})
                    return

                # 4. Agent & Daemon Status
                if path == "/api/ipc/agent/status":
                    daemon_jobs: list[dict[str, Any]] = []
                    jobs_error = ""
                    dstat = state.daemon_status()
                    if dstat["running"]:
                        try:
                            jres = daemon_mod.daemon_http_call(cfg, "/v1/jobs?limit=50", timeout=3)
                            if isinstance(jres, dict) and isinstance(jres.get("jobs"), list):
                                daemon_jobs = jres["jobs"]
                            else:
                                jobs_error = "任务列表格式错误"
                        except Exception as exc:
                            jobs_error = str(exc)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                **self._context(state, dstat),
                                "jobs_error": jobs_error,
                                "daemon_jobs": daemon_jobs,
                                "recent_jobs": root.runner_recent_jobs,
                            },
                        },
                    )
                    return

                # 4.5 Bootstrap & Environment Self-Check
                if path == "/api/ipc/bootstrap/status":
                    self._send_json(200, {"ok": True, "data": state.bootstrap_status()})
                    return
                if path == "/api/ipc/bootstrap/ssh-ca/status":
                    self._send_json(200, {"ok": True, "data": state.ssh_ca_status()})
                    return

                # 5. Local Settings
                if path == "/api/ipc/settings":
                    server, token = state.runner_credentials(cfg)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                "line_name": state.line_name,
                                "desktop": desktop_preferences.load() if state.desktop_shell else None,
                                "locked_project": state.locked_project,
                                "daemon_port": state.daemon_port,
                                "hub_server": server,
                                "runner_configured": bool(token),
                                "runner_device_id": state.runner_device_id,
                                "runner_identity": dict(state.runner_identity),
                                "runner_server_config": dict(state.runner_server_config),
                                "runner_running": state.runner_running,
                                "runner_error": state.runner_error,
                                "runner_autostart": state.runner_autostart,
                                "freeze_remote_jobs": state.freeze_remote_jobs,
                                "settings_file": str(state.settings_path()),
                                "paths": state.probe_paths(),
                            },
                        },
                    )
                    return

                if path.startswith("/api/"):
                    self._send_json(
                        403,
                        {
                            "ok": False,
                            "error": "工控机终端不提供服务端运维接口。",
                        },
                    )
                    return

                self._serve_static(path)
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            if not self._local_request():
                return
            if self.headers.get_content_type() != "application/json":
                self._send_json(415, {"ok": False, "error": "需要 JSON 请求"})
                return
            parsed = urlparse(self.path)
            path = parsed.path
            state = self._instance(parsed)
            if state is None:
                return
            if path.startswith(("/api/ipc/agent/runner/", "/api/ipc/hub/", "/api/ipc/instances/")) or path == "/api/ipc/agent/freeze":
                state = root
            cfg = state.runtime_cfg()

            try:
                body = self._read_json()
                if path == "/api/ipc/instances/add":
                    info = root.add_instance(body["bin_dir"], body.get("name", ""), body.get("project", ""))
                    self._send_json(200, {"ok": True, "data": info})
                    return
                if path == "/api/ipc/instances/remove":
                    with root._instances_lock:
                        child = root.instances[body["id"]]
                        if child.daemon_status()["running"] is not False or child.host_state_live()["running"]:
                            raise ValueError("请先停止此实例的宿主和后台采集服务")
                        del root.instances[child.instance_id]
                        try:
                            root.save_persisted_settings()
                        except Exception:
                            root.instances[child.instance_id] = child
                            raise
                        child.stop_watch_monitor()
                    self._send_json(200, {"ok": True})
                    return
                if path == "/api/ipc/edge/restart":
                    from vision_cli import edge_restart

                    edge_root = edge_restart.find_edge_root(cfg.state_dir)
                    if edge_root is None:
                        raise RuntimeFailure("当前不是已安装的 Edge 客户端，无法自动重启")
                    data = edge_restart.schedule_edge_restart(
                        edge_root,
                        sidecar_pid=os.getpid() if os.name == "nt" else None,
                        delay_seconds=float(body.get("delay_seconds", 1.5)),
                    )
                    self._send_json(200, {"ok": True, "data": data})
                    return
                if path == "/api/ipc/host/image":
                    self._send_json(200, {"ok": True, "data": _live_image(cfg, state.locked_project, body["key"])})
                    return
                if path in ("/api/ipc/monitor/save", "/api/ipc/monitor/start", "/api/ipc/monitor/stop"):
                    action = path.rsplit("/", 1)[1]
                    project = state.locked_project
                    if not project or body.get("project") != project:
                        self._send_json(409, {"ok": False, "error": "绑定工程已变更，请重新打开监测页面"})
                        return
                    with state._lock:
                        if action == "save":
                            if ((cfg.state_dir / "edge_monitor" / "active.json").exists()
                                    and edge_monitor.load_config(cfg, project)["sources"] != body["config"]["sources"]):
                                raise ValueError("请先停止监测再修改配置")
                            edge_monitor.save_config(cfg, project, body["config"])
                            data = edge_monitor.load_config(cfg, project)
                        else:
                            data = daemon_mod.daemon_http_call(cfg, f"/v1/edge-monitor/{action}", method="POST",
                                                               payload={"project": project})
                    self._send_json(200, {"ok": True, "data": data})
                    return

                # Host Lifecycle
                if path in ("/api/ipc/host/start", "/api/ipc/host/preflight"):
                    from vision_cli import win_ui

                    project = state.locked_project
                    diagnose = path.endswith("/preflight")
                    try:
                        data = _edge_preflight(cfg, project, diagnose=diagnose)
                        if not diagnose:
                            result = win_ui.start_host(
                                cfg, project=project, run=bool(body.get("run", True)),
                                ensure_webapi=False, auto_start_cameras=False,
                                allow_empty=data["allow_empty"],
                            )
                            data = {**result, "preflight": data, "host_state": state.host_state_live()}
                        self._send_json(200, {"ok": True, "data": data, "error": None})
                    except CliError as exc:
                        details = dict(getattr(exc, "details", {}) or {})
                        details.setdefault("ok", False)
                        self._send_json(200, {"ok": False, "data": details, "error": str(exc)})
                    return
                if path == "/api/ipc/host/stop":
                    res = host_dom.host_stop(
                        cfg,
                        target="mvp" if edge_monitor.running_host_exe(cfg) == cfg.exe_path else "console",
                        project=state.locked_project or None,
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/host/verify":
                    project = state.locked_project
                    allow_empty = bool(project) and _empty_tree_expected(xs.read_text(cfg.resolve_project_file(project)))
                    self._send_json(200, state.host_verify_live(project or None, allow_empty=allow_empty))
                    return

                # Watch / Checkpoints / Diagnose
                if path == "/api/ipc/watch/scan":
                    if not state.locked_project:
                        self._send_json(400, {"ok": False, "error": "请先在「本机设置」中绑定锁定工程。"})
                        return
                    res = watch_dom.watch_scan(cfg, project=state.locked_project)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/checkpoints/save":
                    targets = body.get("targets") or ["*"]
                    res = runtime_dom.attr_checkpoint(
                        cfg,
                        targets=targets,
                        name=body.get("name"),
                        project=state.locked_project or None,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/checkpoints/rollback":
                    res = runtime_dom.attr_rollback(
                        cfg,
                        checkpoint=str(body.get("checkpoint", "")),
                        expected_project=state.locked_project,
                        strict=True,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/plugins/run":
                    action_id = str(body.get("action") or body.get("action_id") or "").strip()
                    if not action_id:
                        raise ValueError("缺少插件动作 id")
                    params = body.get("params") or {}
                    if not isinstance(params, dict):
                        raise ValueError("params 必须是 JSON 对象")
                    res = plugins_mod.run_action(
                        cfg,
                        action_id,
                        params,
                        apply=bool(body.get("apply", False)),
                        timeout_override=body.get("timeout_seconds"),
                    )
                    payload = _result_to_payload(res)
                    if isinstance(payload.get("data"), dict) and getattr(res, "text", ""):
                        payload["data"]["_summary"] = res.text
                    self._send_json(200, payload)
                    return
                if path == "/api/ipc/plugins/market/install":
                    plugin_id = str(body.get("id") or body.get("plugin_id") or "").strip()
                    requested_version = str(body.get("version") or "").strip()
                    if not plugin_id:
                        raise ValueError("缺少插件 id")
                    client = state.hub_market_client(cfg, timeout=60.0)
                    page = client.list_runner_plugins(query=plugin_id, limit=200)
                    items = page.get("items") if isinstance(page.get("items"), list) else []
                    item = next((row for row in items if isinstance(row, dict) and row.get("id") == plugin_id), None)
                    if item is None:
                        raise ValueError(f"Hub 插件市场未找到插件：{plugin_id}")
                    version = requested_version or str(item.get("latest_version") or "")
                    version_obj = next(
                        (row for row in (item.get("versions") or [])
                         if isinstance(row, dict) and str(row.get("version")) == version),
                        None,
                    )
                    if version_obj is None:
                        raise ValueError(f"未找到插件版本：{plugin_id}@{version}")
                    if version_obj.get("status") != "active":
                        raise ValueError(f"插件版本已禁用：{plugin_id}@{version}")
                    sha256 = str(version_obj.get("sha256") or "")
                    package = client.download_runner_plugin_package(
                        plugin_id, version, expected_sha256=sha256 or None
                    )
                    result = plugin_market.install_package_bytes(
                        package,
                        {"id": plugin_id, "version": version, "sha256": sha256},
                        dest_root=plugins_mod.default_install_dir(cfg),
                        replace=True,
                        source={"hub_server": client.server_url, "source": "edge-market"},
                    )
                    self._send_json(200, {"ok": True, "data": {
                        **result,
                        "plugin_id": plugin_id,
                        "version": result.get("version") or version,
                        "sha256": sha256,
                        "hub_server": client.server_url,
                        "installed_plugins": plugins_mod.plugin_inventory(cfg),
                    }})
                    return
                if path == "/api/ipc/diagnose/export":
                    if not state.locked_project:
                        self._send_json(400, {"ok": False, "error": "请先在「本机设置」中绑定锁定工程。"})
                        return
                    res = hub_dom.hub_field_diagnose(
                        cfg,
                        project=state.locked_project,
                        out_dir=str(body.get("out_dir", "diag_report")),
                        live=bool(body.get("live", False)),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # Hardware & Comm Tests
                if path == "/api/ipc/comm/tcp-test":
                    res = comm_dom.tcp_test(
                        cfg,
                        host=str(body.get("host", "127.0.0.1")),
                        port=int(body.get("port", 502)),
                        send=body.get("send"),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/comm/serial-test":
                    res = comm_dom.serial_test(
                        cfg,
                        port=str(body.get("port", "")),
                        baud=int(body.get("baud", 9600)),
                        send=body.get("send"),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # Real Daemon & Runner Controls
                if path == "/api/ipc/agent/daemon/start":
                    current = state.daemon_status()
                    if current["running"] is None:
                        self._send_json(503, {"ok": False, "error": current["error"]})
                        return
                    if current["running"]:
                        self._send_json(200, {"ok": True, "data": {**current, "already_running": True}})
                        return
                    info = daemon_mod.start_daemon_background(cfg, port=state.daemon_port)
                    self._send_json(200, {"ok": True, "data": info})
                    return
                if path == "/api/ipc/agent/daemon/stop":
                    info = daemon_mod.stop_daemon_background(cfg)
                    self._send_json(200, {"ok": True, "data": info})
                    return
                if path == "/api/ipc/agent/runner/start":
                    self._send_json(200, {"ok": True, "data": state.start_runner()})
                    return
                if path == "/api/ipc/agent/runner/stop":
                    self._send_json(200, {"ok": True, "data": state.stop_runner()})
                    return
                if path == "/api/ipc/agent/freeze":
                    freeze = bool(body.get("freeze", not state.freeze_remote_jobs))
                    state.freeze_remote_jobs = freeze
                    if freeze and state.runner_running:
                        state.stop_runner()
                    state.save_persisted_settings()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                "freeze_remote_jobs": state.freeze_remote_jobs,
                                "runner_running": state.runner_running,
                            },
                        },
                    )
                    return

                # Bootstrap Auto-Discover & Run
                if path == "/api/ipc/bootstrap/auto-discover":
                    self._send_json(200, {"ok": True, "data": state.auto_discover_mvplatform()})
                    return
                if path == "/api/ipc/bootstrap/ssh-ca/fetch":
                    res = state.fetch_hub_ssh_ca(str(body.get("hub_server", "")))
                    self._send_json(200 if res.get("ok") else 400, {"ok": bool(res.get("ok")), "data": res, "error": res.get("error", "")})
                    return
                if path == "/api/ipc/bootstrap/ssh-ca/apply":
                    dry_run = body.get("dry_run") is not False
                    res = state.configure_ssh_ca(
                        ca_public_key=str(body.get("ca_public_key", "")),
                        principal=str(body.get("principal", "vision")),
                        port=int(body.get("port", 22)),
                        dry_run=dry_run,
                        install_openssh=bool(body.get("install_openssh", False)),
                    )
                    self._send_json(200 if res.get("ok") else 400, {"ok": bool(res.get("ok")), "data": res, "error": res.get("error", "")})
                    return
                if path == "/api/ipc/bootstrap/run":
                    apply_mode = bool(body.get("apply", False))
                    res = state.run_bootstrap(
                        apply=apply_mode,
                        install_ssh_server=bool(body.get("install_ssh_server", True)),
                        register_daemon=bool(body.get("register_daemon", True)),
                        ssh_port=int(body.get("ssh_port", 22)),
                    )
                    self._send_json(200 if res.get("ok") else 400, {"ok": bool(res.get("ok")), "data": res, "error": res.get("error", "")})
                    return

                if path == "/api/ipc/hub/ready":
                    address = str(body.get("hub_server") or "").strip()
                    parsed = urlparse(address)
                    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
                        self._send_json(400, {"ok": False, "error": "请填写完整的 HTTP 或 HTTPS 服务器地址，不含凭据或查询参数。"})
                        return
                    try:
                        ready = HubClient(address, timeout=5).request_json("GET", "/health/ready", auth=False)
                        if not isinstance(ready, dict) or ready.get("status") != "ready":
                            raise ValueError("not ready")
                    except (CliError, OSError, ValueError):
                        self._send_json(502, {"ok": False, "error": "Hub 未就绪，请检查地址和网络。"})
                        return
                    self._send_json(200, {"ok": True, "data": {"ready": True}})
                    return
                if path == "/api/ipc/hub/activate":
                    try:
                        autostart = body.get("runner_autostart")
                        result = state.activate_runner(
                            hub_server=str(body.get("hub_server") or ""),
                            activation_code=str(body.get("activation_code") or ""),
                            runner_autostart=autostart if isinstance(autostart, bool) else None,
                        )
                    except (CliError, ValueError) as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, {"ok": True, "data": result})
                    return
                # Existing installations use settings/save, including wizard reconfiguration.
                if path == "/api/ipc/onboarding/complete":
                    if state.is_initialized():
                        self._send_json(403, {"ok": False, "error": "本机已完成初始化，请从本机设置修改配置。"})
                        return
                # Settings Probe & Save
                if path == "/api/ipc/settings/probe":
                    probed = state.probe_paths(
                        bin_dir=body.get("bin_dir"),
                        project_dir=body.get("project_dir"),
                        state_dir=body.get("state_dir"),
                    )
                    self._send_json(200, {"ok": True, "data": probed})
                    return
                if path in ("/api/ipc/settings/save", "/api/ipc/onboarding/complete"):
                    if state is not root:
                        with root._instances_lock, state._lock:
                            state.bind_project(body.get("locked_project", state.locked_project))
                            state.line_name = body.get("line_name", state.line_name).strip()
                            root.save_persisted_settings()
                        self._send_json(200, {"ok": True, "data": {"context": self._context(state)}})
                        return
                    for child in list(root.instances.values()):
                        if (Path(body.get("bin_dir") or cfg.bin_dir).resolve() == child.runtime_cfg().bin_dir
                                or Path(body.get("state_dir") or cfg.state_dir).resolve() == child.runtime_cfg().state_dir
                                or int(body.get("daemon_port") or state.daemon_port) == child.daemon_port):
                            raise ValueError("运行目录、状态目录或采集端口已分配给其他实例")
                    if body.get("runner_autostart") is True:
                        server, token = state.runner_credentials(cfg)
                        requested = str(body.get("hub_server", server)).strip().rstrip("/")
                        if not requested or not (str(body.get("runner_token") or "").strip() or (server == requested and token)):
                            self._send_json(400, {"ok": False, "error": "自动接单需要服务器地址和设备令牌。"})
                            return
                    if (cfg.state_dir / "edge_monitor" / "active.json").exists() and (
                        body.get("locked_project", state.locked_project).strip() != state.locked_project
                        or any(Path(body[key]).resolve() != getattr(cfg, key)
                               for key in ("state_dir", "bin_dir", "project_dir") if body.get(key))
                    ):
                        self._send_json(409, {"ok": False, "error": "请先停止数据监测，再切换工程或运行目录"})
                        return
                    runner_affecting = bool(
                        body.get("runner_token")
                        or str(body.get("hub_server", state.hub_server_override)).strip().rstrip("/") != state.runner_credentials(cfg)[0]
                        or any(Path(body[key]).resolve() != getattr(cfg, key)
                               for key in ("state_dir", "bin_dir", "project_dir") if body.get(key))
                    )
                    was_runner_running = bool(state.runner_running)
                    if was_runner_running and runner_affecting:
                        if not state.pause_runner_for_reload():
                            self._send_json(409, {
                                "ok": False,
                                "error": "Runner 正在执行任务，已请求停止；当前设置尚未保存，请等待任务结束后重试。",
                            })
                            return
                    if state.desktop_shell and "desktop" in body:
                        try:
                            with state._lock:
                                desktop_preferences.save(body["desktop"])
                        except (ValueError, AttributeError) as exc:
                            self._send_json(400, {"ok": False, "error": str(exc)})
                            return
                    if "line_name" in body:
                        state.line_name = str(body["line_name"]).strip()
                    if "locked_project" in body:
                        state.locked_project = str(body["locked_project"]).strip()
                    if "bin_dir" in body:
                        state.bin_dir = str(body["bin_dir"]).strip()
                    if "project_dir" in body:
                        state.project_dir = str(body["project_dir"]).strip()
                    if "state_dir" in body:
                        state.state_dir = str(body["state_dir"]).strip()
                    if "daemon_port" in body and int(body["daemon_port"]) > 0:
                        state.daemon_port = int(body["daemon_port"])
                    if "hub_server" in body:
                        if state.runner_credentials(cfg)[0] != str(body["hub_server"]).strip().rstrip("/"):
                            state.runner_token_override = ""
                            state.runner_autostart = False
                            state.runner_identity = {}
                            state.runner_server_config = {}
                        state.hub_server_override = str(body["hub_server"]).strip().rstrip("/")
                    if body.get("runner_token"):
                        state.runner_token_override = str(body["runner_token"]).strip()
                        state.runner_identity = {}
                        state.runner_server_config = {}
                    if "runner_autostart" in body:
                        state.runner_autostart = body["runner_autostart"] is True
                    saved_path = state.save_persisted_settings()
                    runner_restarted = False
                    if not state.freeze_remote_jobs:
                        if was_runner_running and runner_affecting:
                            runner_restarted = bool(state.start_runner().get("running"))
                        elif body.get("runner_autostart") is True:
                            state.start_runner()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                "saved_to": str(saved_path),
                                "runner_restarted": runner_restarted,
                                "context": state.locked_context(),
                            },
                        },
                    )
                    return

                self._send_json(403, {"ok": False, "error": "禁止执行未授权的运维写操作。"})
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return IPCBridgeHandler


def _retention_loop(state: IPCBridgeState) -> None:
    """Hourly background retention even when no daemon is running."""
    from vision_cli import retention as retention_mod

    # Give startup/UI work time to settle; tests normally finish before this.
    if _RETENTION_STOP.wait(60.0):
        return
    while not _RETENTION_STOP.is_set():
        try:
            with state._instances_lock:
                states = [state, *state.instances.values()]
            for item in states:
                try:
                    retention_mod.maybe_run_retention(item.runtime_cfg())
                except Exception:
                    continue
        except Exception:
            pass
        if _RETENTION_STOP.wait(3600.0):
            return


_RETENTION_STOP = threading.Event()


def _refresh_stale_daemons(state: IPCBridgeState) -> None:
    """Restart idle resident daemons left on an older runtime after Edge update."""
    time.sleep(1.5)
    try:
        with state._instances_lock:
            states = [state, *state.instances.values()]
    except Exception:
        return
    for item in states:
        try:
            cfg = item.runtime_cfg()
            live = daemon_mod.connect_running_daemon(cfg, timeout=1.0)
            if live is None:
                continue
            _meta, status = live
            if not status.get("stale_code"):
                continue
            if (cfg.state_dir / "edge_monitor" / "active.json").exists():
                continue
            jobs = status.get("collectors") or []
            if any(bool(j.get("thread_alive")) or j.get("state") == "running" for j in jobs):
                continue
            daemon_mod.stop_daemon_background(cfg, timeout=3.0)
            daemon_mod.start_daemon_background(cfg, port=item.daemon_port)
        except Exception:
            continue


def start_bridge_server(
    dist_dir: Path,
    port: int = 0,
    *,
    desktop_shell: bool = False,
    watch_interval: float | None = None,
) -> tuple[ThreadingHTTPServer, IPCBridgeState, int]:
    state = IPCBridgeState(dist_dir=dist_dir, desktop_shell=desktop_shell)
    handler = make_handler(state)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="ipc-bridge-http", daemon=True)
    thread.start()
    if desktop_shell:
        state.start_watch_monitor(interval=watch_interval)
        for child in state.instances.values():
            child.start_watch_monitor(interval=watch_interval)
        threading.Thread(target=_retention_loop, args=(state,), name="edge-retention", daemon=True).start()
        threading.Thread(target=_refresh_stale_daemons, args=(state,), name="edge-daemon-refresh", daemon=True).start()
    if desktop_shell and state.runner_autostart and not state.freeze_remote_jobs:
        state.start_runner()
    return server, state, actual_port
