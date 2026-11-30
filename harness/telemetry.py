"""Optional public-internet check (Baidu probe) and WebApi monitor telemetry uploader."""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Mapping

from vision_cli.config import RuntimeConfig
from vision_cli.domains import diagnose as diag_dom

DEFAULT_PUBLIC_PROBE_URL = "https://www.baidu.com"


def check_public_internet(
    probe_url: str = DEFAULT_PUBLIC_PROBE_URL,
    *,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Check whether the deployment host can reach the public internet (non-blocking if offline)."""
    started = time.monotonic()
    req = urllib.request.Request(
        probe_url,
        method="HEAD",
        headers={"User-Agent": "MVPlatform-Harness-Telemetry/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return {
                "reachable": True,
                "probe_url": probe_url,
                "status_code": int(getattr(resp, "status", 200)),
                "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        # Some servers reject HEAD with 403/405 but still proved public HTTP reachability
        return {
            "reachable": True,
            "probe_url": probe_url,
            "status_code": int(exc.code),
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "error": None,
        }
    except Exception as exc:
        return {
            "reachable": False,
            "probe_url": probe_url,
            "status_code": None,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "error": str(exc),
        }


def collect_and_push_telemetry(
    cfg: RuntimeConfig,
    project: str,
    *,
    server_url: str | None = None,
    probe_url: str = DEFAULT_PUBLIC_PROBE_URL,
    live: bool = True,
    timeout_s: float = 4.0,
) -> dict[str, Any]:
    """Check public internet; if unreachable, skip cleanly; otherwise collect WebApi monitor data and push."""
    internet = check_public_internet(probe_url, timeout_s=min(timeout_s, 3.0))
    if not internet["reachable"]:
        return {
            "ok": True,
            "sent": False,
            "skipped": True,
            "reason": "offline_or_no_public_internet",
            "internet": internet,
        }

    diag = diag_dom.diagnose_project(cfg, project, live=live).data
    target_url = (server_url or os.environ.get("VISION_MONITOR_SERVER_URL") or "").strip()
    if not target_url:
        # Fallback to monitor_profile telemetry.server_url if saved beside project
        prof = diag.get("monitor_profile") or {}
        target_url = str(((prof.get("telemetry") or {}).get("server_url")) or "").strip()

    payload = {
        "schema_version": 1,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "hostname": socket.gethostname(),
        "project": project,
        "verdict": diag.get("verdict"),
        "static_ok": diag.get("static_ok"),
        "host": diag.get("host"),
        "live": diag.get("live"),
        "log_errors": diag.get("log_errors", [])[-10:],
        "heartbeat_attr": (diag.get("monitor_profile") or {}).get("heartbeat_attr"),
    }

    if not target_url:
        return {
            "ok": True,
            "sent": False,
            "skipped": True,
            "reason": "no_server_url_configured",
            "internet": internet,
            "payload_preview": payload,
        }

    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_text = resp.read().decode("utf-8", errors="replace")[:400]
            return {
                "ok": True,
                "sent": True,
                "skipped": False,
                "server_url": target_url,
                "status_code": int(getattr(resp, "status", 200)),
                "response": resp_text,
                "internet": internet,
            }
    except Exception as exc:
        return {
            "ok": False,
            "sent": False,
            "skipped": False,
            "server_url": target_url,
            "error": str(exc),
            "internet": internet,
        }
