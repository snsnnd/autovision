"""Local HTTP bridge for AutoVision IPC Edge Client (Zero-Ops Production Guard)."""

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

from vision_cli.config import RuntimeConfig
from vision_cli.domains import buffer as buffer_dom
from vision_cli.domains import cam as cam_dom
from vision_cli.domains import comm as comm_dom
from vision_cli.domains import diagnose as diagnose_dom
from vision_cli.domains import host as host_dom
from vision_cli.domains import hub as hub_dom
from vision_cli.domains import runtime as runtime_dom
from vision_cli.domains import watch as watch_dom
from vision_cli.errors import CliError
from vision_cli.hub_client import load_hub_settings


def _result_to_payload(res: Any) -> dict[str, Any]:
    if hasattr(res, "to_dict"):
        return res.to_dict()
    if isinstance(res, dict):
        return res
    return {"ok": True, "data": res}


@dataclass
class IPCBridgeState:
    """In-process bridge state for the locked local production line."""

    dist_dir: Path
    locked_project: str = field(
        default_factory=lambda: os.environ.get("AUTOVISION_IPC_PROJECT", "SMT-Line3-AOI")
    )
    line_name: str = field(
        default_factory=lambda: os.environ.get("AUTOVISION_IPC_LINE", "3号贴片线 · AOI工位-02")
    )
    daemon_running: bool = False
    daemon_port: int = 18790
    runner_running: bool = False
    runner_stop_event: threading.Event | None = None
    runner_thread: threading.Thread | None = None
    runner_recent_jobs: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def runtime_cfg(self) -> RuntimeConfig:
        return RuntimeConfig.load()

    def locked_context(self) -> dict[str, Any]:
        settings = load_hub_settings(self.runtime_cfg())
        return {
            "project": self.locked_project,
            "line_name": self.line_name,
            "mode": "ipc_zero_ops",
            "hub_server": getattr(settings, "server", "") or "",
            "runner_configured": bool(getattr(settings, "runner_token", "")),
            "daemon_running": self.daemon_running,
            "daemon_port": self.daemon_port,
            "runner_running": self.runner_running,
        }

    def start_runner(self) -> dict[str, Any]:
        with self._lock:
            if self.runner_running:
                return {"running": True, "message": "Runner 已在运行中"}
            settings = load_hub_settings(self.runtime_cfg())
            if not getattr(settings, "server", "") or not getattr(settings, "runner_token", ""):
                return {
                    "running": False,
                    "error": "本机尚未配置 Hub Runner 凭证，请联系工程师完成设备注册。",
                }
            stop_evt = threading.Event()
            self.runner_stop_event = stop_evt
            self.runner_running = True

            def _on_job_done(info: dict[str, Any]) -> None:
                with self._lock:
                    self.runner_recent_jobs.insert(
                        0,
                        {
                            "job_id": info.get("job_id") or info.get("id") or "job",
                            "kind": info.get("kind") or "runner_job",
                            "status": info.get("status") or "completed",
                            "duration_s": info.get("duration_s"),
                            "finished_at": time.strftime("%H:%M:%S"),
                        },
                    )
                    self.runner_recent_jobs = self.runner_recent_jobs[:20]

            def _worker() -> None:
                from vision_cli import hub_runner

                try:
                    hub_runner.run_loop(
                        self.runtime_cfg(),
                        stop_event=stop_evt,
                        on_job_done=_on_job_done,
                    )
                except Exception:
                    pass
                finally:
                    with self._lock:
                        self.runner_running = False

            t = threading.Thread(target=_worker, name="ipc-hub-runner", daemon=True)
            self.runner_thread = t
            t.start()
            return {"running": True, "message": "Hub Runner 接单代理已启动"}

    def stop_runner(self) -> dict[str, Any]:
        with self._lock:
            if self.runner_stop_event is not None:
                self.runner_stop_event.set()
            self.runner_running = False
            return {"running": False, "message": "已发送停止信号给 Hub Runner"}


def make_handler(state: IPCBridgeState) -> type[BaseHTTPRequestHandler]:
    class IPCBridgeHandler(BaseHTTPRequestHandler):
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
            if not body:
                return {}
            return json.loads(body.decode("utf-8"))

        def _serve_static(self, raw_path: str) -> None:
            rel = raw_path.lstrip("/") or "index.html"
            candidate = (state.dist_dir / rel).resolve()
            dist_root = state.dist_dir.resolve()
            if not str(candidate).startswith(str(dist_root)) or not candidate.is_file():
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

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            cfg = state.runtime_cfg()

            try:
                if path == "/api/ipc/context":
                    self._send_json(200, {"ok": True, "data": state.locked_context()})
                    return

                # 1. Line Guard (Host + Snap + Buffer Collage + Logs)
                if path == "/api/ipc/host/state":
                    res = host_dom.host_state(cfg)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/host/logs":
                    tail = int(qs.get("tail", ["40"])[0])
                    errors_only = qs.get("errors_only", ["0"])[0] == "1"
                    res = host_dom.host_logs(cfg, tail=tail, errors_only=errors_only)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/buffer/list":
                    status = qs.get("status", [None])[0]
                    limit = int(qs.get("limit", ["24"])[0])
                    res = buffer_dom.buffer_list(cfg, state.locked_project, status=status, limit=limit)
                    self._send_json(200, _result_to_payload(res))
                    return

                # 2. Hardware & Comm Check
                if path == "/api/ipc/cam/scan":
                    res = cam_dom.cam_scan(cfg)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/cam/native-status":
                    comp = qs.get("comp", [None])[0]
                    res = cam_dom.cam_native_status(cfg, comp=comp)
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

                # 3. Emergency Vault (Checkpoints, Watch)
                if path == "/api/ipc/checkpoints":
                    res = runtime_dom.attr_checkpoint_list(cfg, project=state.locked_project, limit=30)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/watch/status":
                    res = watch_dom.watch_status(cfg, project=state.locked_project)
                    self._send_json(200, _result_to_payload(res))
                    return

                # 4. Agent & Daemon Status
                if path == "/api/ipc/agent/status":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "data": {
                                **state.locked_context(),
                                "recent_jobs": state.runner_recent_jobs,
                            },
                        },
                    )
                    return

                if path.startswith("/api/"):
                    self._send_json(
                        403,
                        {
                            "ok": False,
                            "error": "工控机终端处于零运维锁定模式，禁止访问服务端运维接口。",
                        },
                    )
                    return

                self._serve_static(path)
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            cfg = state.runtime_cfg()

            try:
                body = self._read_json()

                # Host Lifecycle (locked to current project)
                if path == "/api/ipc/host/start":
                    res = host_dom.host_start(
                        cfg,
                        project=state.locked_project,
                        run=bool(body.get("run", True)),
                        ensure_webapi=True,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/host/stop":
                    res = host_dom.host_stop(cfg, project=state.locked_project, force=bool(body.get("force", False)))
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/host/verify":
                    res = host_dom.host_verify(cfg, project=state.locked_project)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/runtime/snap":
                    res = runtime_dom.snap(
                        cfg,
                        comp=str(body.get("comp", "")),
                        project=state.locked_project,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # Hardware & Comm Tests
                if path == "/api/ipc/cam/preview":
                    res = cam_dom.cam_preview(
                        cfg,
                        serial=body.get("serial"),
                        index=body.get("index"),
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
                if path == "/api/ipc/comm/tcp-test":
                    res = comm_dom.tcp_test(
                        cfg,
                        host=str(body.get("host", "127.0.0.1")),
                        port=int(body.get("port", 502)),
                        send=body.get("send"),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # Emergency Vault Actions
                if path == "/api/ipc/checkpoints/save":
                    targets = body.get("targets") or ["*"]
                    res = runtime_dom.attr_checkpoint(
                        cfg,
                        targets=targets,
                        name=body.get("name"),
                        project=state.locked_project,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/checkpoints/rollback":
                    res = runtime_dom.attr_rollback(
                        cfg,
                        checkpoint=str(body.get("checkpoint", "")),
                        strict=True,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/cam/trigger-save":
                    res = cam_dom.cam_trigger_save(
                        cfg,
                        comp=str(body.get("comp", "Camera1")),
                        name=body.get("name"),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/cam/trigger-restore":
                    res = cam_dom.cam_trigger_restore(
                        cfg,
                        snapshot_id=str(body.get("snapshot_id", "")),
                        strict=True,
                        apply=True,
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/buffer/pin":
                    res = buffer_dom.buffer_pin(
                        cfg,
                        project=state.locked_project,
                        capture_id=str(body.get("capture_id", "")),
                        pinned=bool(body.get("pinned", True)),
                        note=body.get("note"),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/watch/scan":
                    res = watch_dom.watch_scan(cfg, project=state.locked_project)
                    self._send_json(200, _result_to_payload(res))
                    return
                if path == "/api/ipc/diagnose/export":
                    res = hub_dom.hub_field_diagnose(
                        cfg,
                        project=state.locked_project,
                        out_dir=str(body.get("out_dir", "diag_report")),
                        live=bool(body.get("live", False)),
                    )
                    self._send_json(200, _result_to_payload(res))
                    return

                # Agent Daemon & Runner Controls
                if path == "/api/ipc/agent/daemon/toggle":
                    enable = bool(body.get("enable", not state.daemon_running))
                    state.daemon_running = enable
                    self._send_json(
                        200,
                        {"ok": True, "data": {"daemon_running": state.daemon_running, "daemon_port": state.daemon_port}},
                    )
                    return
                if path == "/api/ipc/agent/runner/start":
                    self._send_json(200, {"ok": True, "data": state.start_runner()})
                    return
                if path == "/api/ipc/agent/runner/stop":
                    self._send_json(200, {"ok": True, "data": state.stop_runner()})
                    return

                self._send_json(403, {"ok": False, "error": "禁止执行未授权的运维写操作。"})
            except CliError as exc:
                self._send_json(400, {"ok": False, "error": str(exc), "code": exc.code})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return IPCBridgeHandler


def start_bridge_server(dist_dir: Path, port: int = 0) -> tuple[ThreadingHTTPServer, IPCBridgeState, int]:
    state = IPCBridgeState(dist_dir=dist_dir)
    handler = make_handler(state)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="ipc-bridge-http", daemon=True)
    thread.start()
    return server, state, actual_port
