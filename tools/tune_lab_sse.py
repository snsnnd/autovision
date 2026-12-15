"""Minimal real-time Tune Lab client for the vision_cli daemon.

The tool talks only to the daemon HTTP API:

* ``GET  /v1/status``  - daemon capabilities and active request ids.
* ``GET  /v1/events``  - Server-Sent Events for one ``request_id``.
* ``POST /v1/control`` - pause/resume/cancel a request (newer daemons only).

It is intentionally standalone (stdlib only) and never imports the daemon
implementation, so it can be pointed at an already running ``vision_cli``
daemon without touching ``vision_cli/**``.

Usage::

    python tools/tune_lab_sse.py --list
    python tools/tune_lab_sse.py --request-id <id>
    python tools/tune_lab_sse.py --base http://127.0.0.1:62688 --token <t> --request-id <id>
    python tools/tune_lab_sse.py --headless-check --request-id demo

If ``--base``/``--token`` are omitted, daemon metadata is discovered from
``<state_dir>/daemon/vcli_daemon.json``.  The state directory defaults to
``$VISION_STATE_DIR`` or ``<repo>/.state``.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

DAEMON_META_REL = Path("daemon") / "vcli_daemon.json"
LAST_REQUEST_REL = Path("daemon") / "last_request.json"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EVENT_TYPES = ("start", "progress", "log", "metric", "state", "result", "error", "done")
CONTROL_ACTIONS = ("pause", "resume", "cancel")
REDACTED_TOKEN = "***"
DEFAULT_HTTP_TIMEOUT_S = 3.0
DEFAULT_SSE_TIMEOUT_S = 30.0
UI_POLL_MS = 80
NOT_FOUND_RETRIES = 5
RETRY_DELAY_S = 1.0


class TuneLabError(RuntimeError):
    """Base error for Tune Lab operations."""


class HttpRequestError(TuneLabError):
    """A JSON HTTP request failed."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ControlUnsupported(TuneLabError):
    """The daemon does not expose ``POST /v1/control`` (HTTP 404)."""


class ControlRequestError(TuneLabError):
    """A control request was rejected or unreachable."""


@dataclass(frozen=True)
class Connection:
    base: str
    token: str
    state_dir: Path
    meta: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Discovery / URL helpers
# ---------------------------------------------------------------------------


def default_state_dir() -> Path:
    """Best-effort state directory for the repository (no daemon imports)."""
    env = os.environ.get("VISION_STATE_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path(__file__).resolve().parent.parent / ".state").resolve()


def daemon_meta_path(state_dir: str | Path) -> Path:
    return Path(state_dir).expanduser() / DAEMON_META_REL


def load_daemon_meta(state_dir: str | Path) -> dict[str, Any] | None:
    """Load ``<state_dir>/daemon/vcli_daemon.json``; return ``None`` if absent/invalid."""
    path = daemon_meta_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def last_request_path(state_dir: str | Path) -> Path:
    return Path(state_dir).expanduser() / LAST_REQUEST_REL


def load_last_request(state_dir: str | Path) -> dict[str, Any] | None:
    """Load ``<state_dir>/daemon/last_request.json`` written by a CLI launch.

    Returns ``None`` when the file is absent/invalid or its ``request_id`` is
    not a valid daemon id. This is only a discovery hint: a stale file is
    harmless because Tune Lab still falls back to live ``/v1/status`` data.
    """
    try:
        raw = last_request_path(state_dir).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    rid = data.get("request_id")
    if not isinstance(rid, str) or not REQUEST_ID_RE.match(rid):
        return None
    return data


def _request_ids_from_field(status: dict[str, Any], field: str) -> tuple[list[str], bool]:
    raw = status.get(field)
    if not isinstance(raw, list):
        return [], False
    request_ids: list[str] = []
    for item in raw:
        if isinstance(item, str):
            request_ids.append(item)
        elif isinstance(item, dict):
            rid = item.get("request_id") or item.get("id")
            if rid:
                request_ids.append(str(rid))
    return request_ids, True


def normalize_base(base: str) -> str:
    """Normalize a daemon base URL (adds ``http://`` and strips trailing ``/``)."""
    text = str(base or "").strip()
    if not text:
        raise ValueError("base URL 不能为空")
    if "://" not in text:
        text = "http://" + text
    return text.rstrip("/")


def validate_request_id(request_id: str | None) -> str:
    """Validate a daemon request id (1-64 chars of ``[A-Za-z0-9_-]``)."""
    text = str(request_id or "").strip()
    if not text:
        raise ValueError("request_id 不能为空")
    if not REQUEST_ID_RE.match(text):
        raise ValueError(f"非法 request_id: {request_id!r}（只允许 1-64 位字母/数字/下划线/连字符）")
    return text


def resolve_connection(
    state_dir: str | Path | None = None,
    base: str | None = None,
    token: str | None = None,
) -> Connection:
    """Resolve base URL/token from explicit arguments and daemon metadata."""
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    meta = load_daemon_meta(resolved_state)
    explicit_base = str(base or "").strip()
    if explicit_base:
        resolved_base = explicit_base
    else:
        if not meta:
            raise TuneLabError(f"未找到 daemon 元数据: {daemon_meta_path(resolved_state)}")
        host = str(meta.get("host") or "127.0.0.1")
        port = meta.get("port")
        if port in (None, ""):
            raise TuneLabError(f"daemon 元数据缺少 port: {daemon_meta_path(resolved_state)}")
        resolved_base = f"http://{host}:{port}"
    resolved_token = str(token or (meta or {}).get("token") or "")
    if not resolved_token:
        raise TuneLabError("缺少 X-VCLI-Token（daemon 元数据无 token，且未传 --token）")
    return Connection(
        base=normalize_base(resolved_base),
        token=resolved_token,
        state_dir=resolved_state,
        meta=meta,
    )


def sse_url(
    base: str,
    request_id: str,
    *,
    token: str | None = None,
    after_seq: int | None = None,
) -> str:
    """Build ``GET /v1/events`` URL.

    ``token`` (when given) is placed in the query string for browser
    ``EventSource`` compatibility; the Tk client itself sends the header.
    ``after_seq`` requests replay of events newer than that sequence number.
    """
    params: dict[str, Any] = {"request_id": str(request_id)}
    if token is not None:
        params["token"] = str(token)
    if after_seq is not None:
        params["after_seq"] = int(after_seq)
    query = urllib.parse.urlencode(params)
    return f"{normalize_base(base)}/v1/events?{query}"


def control_url(base: str) -> str:
    return f"{normalize_base(base)}/v1/control"


def status_url(base: str) -> str:
    return f"{normalize_base(base)}/v1/status"


def redact_token(url: str) -> str:
    """Hide ``token=...`` query values before printing a URL."""
    return re.sub(r"([?&]token=)[^&]*", rf"\g<1>{REDACTED_TOKEN}", str(url))


# ---------------------------------------------------------------------------
# SSE parsing
# ---------------------------------------------------------------------------


def parse_sse_line(line: str | bytes) -> tuple[str, str]:
    """Split one SSE line into ``(field, value)``.

    Blank lines return ``("", "")``; comment lines (heartbeats) return
    ``("comment", ...)``.  A single leading space after ``:`` is stripped per
    the SSE specification.
    """
    text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
    text = text.rstrip("\r\n")
    if not text:
        return ("", "")
    if text.startswith(":"):
        return ("comment", text[1:].lstrip(" "))
    field, sep, value = text.partition(":")
    if not sep:
        return (field, "")
    if value.startswith(" "):
        value = value[1:]
    return (field, value)


class SseParser:
    """Incremental SSE decoder.

    Feed arbitrary text chunks with :meth:`feed`; complete JSON ``data`` frames
    are returned as dictionaries.  Comments and unknown fields are ignored.
    Multi-line ``data:`` fields are joined with ``\\n`` as required by SSE.
    Incomplete events are discarded by :meth:`close`.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._data: list[str] = []
        self._event: str | None = None

    def feed(self, chunk: str | bytes) -> list[dict[str, Any]]:
        text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
        self._buffer += text
        events: list[dict[str, Any]] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
        return events

    def close(self) -> list[dict[str, Any]]:
        """Process a final line without newline, then drop any incomplete event."""
        events: list[dict[str, Any]] = []
        if self._buffer:
            line, self._buffer = self._buffer, ""
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
        self._data.clear()
        self._event = None
        return events

    def _consume_line(self, line: str) -> dict[str, Any] | None:
        field, value = parse_sse_line(line)
        if field == "":
            return self._dispatch()
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        # "id" and "retry" (and unknown fields) are irrelevant here.
        return None

    def _dispatch(self) -> dict[str, Any] | None:
        if not self._data:
            self._event = None
            return None
        payload = "\n".join(self._data)
        self._data.clear()
        self._event = None
        try:
            parsed = json.loads(payload)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None


def parse_sse_stream(lines: Iterable[str | bytes]) -> Iterator[dict[str, Any]]:
    """Parse an iterable of raw SSE chunks/lines into event dictionaries."""
    parser = SseParser()
    for chunk in lines:
        for event in parser.feed(chunk):
            yield event
    for event in parser.close():
        yield event


def iter_sse_events(
    url: str,
    *,
    token: str | None = None,
    timeout: float = DEFAULT_SSE_TIMEOUT_S,
    stop_event: threading.Event | None = None,
) -> Iterator[dict[str, Any]]:
    """Open an SSE URL with the token header and yield parsed event dicts."""
    headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
    if token:
        headers["X-VCLI-Token"] = str(token)
    request = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        for event in parse_sse_stream(response):
            if stop_event is not None and stop_event.is_set():
                return
            yield event


# ---------------------------------------------------------------------------
# JSON HTTP helpers (status / control)
# ---------------------------------------------------------------------------


def _request_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["X-VCLI-Token"] = str(token)
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail_raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(detail_raw)
                detail = str(parsed.get("error") or detail_raw) if isinstance(parsed, dict) else detail_raw
            except ValueError:
                detail = detail_raw
        except OSError:
            detail = ""
        message = f"daemon HTTP {exc.code}: {detail or exc.reason}"
        raise HttpRequestError(message, status=int(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HttpRequestError(f"无法连接 vision_cli daemon ({url}): {exc}") from exc
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HttpRequestError(f"daemon 返回非 JSON 响应: {url}") from exc
    if not isinstance(parsed, dict):
        raise HttpRequestError(f"daemon 返回非 JSON 对象: {url}")
    return parsed


def fetch_status(
    base: str,
    token: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
) -> dict[str, Any]:
    return _request_json(status_url(base), token=token, timeout=timeout)


def active_requests_from_status(status: dict[str, Any]) -> tuple[list[str], bool]:
    """Return ``(request_ids, field_present)`` from a ``/v1/status`` payload."""
    return _request_ids_from_field(status, "active_requests")


def recent_requests_from_status(status: dict[str, Any]) -> tuple[list[str], bool]:
    """Return ``(request_ids, field_present)`` for finished requests within TTL."""
    return _request_ids_from_field(status, "recent_requests")


def discover_requests(
    status: dict[str, Any],
    last_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine ``/v1/status`` discovery fields with the last-launch hint.

    ``requests`` is the de-duplicated active-then-recent order used by the GUI
    combo box. ``suggested_request`` is only set when nothing is active and a
    valid ``last_request.request_id`` is available, so a GUI can default to the
    run the user just launched even before (or after) it becomes visible.
    """
    active, active_present = active_requests_from_status(status)
    recent, recent_present = recent_requests_from_status(status)
    combined: list[str] = []
    seen: set[str] = set()
    for rid in [*active, *recent]:
        if rid and rid not in seen:
            seen.add(rid)
            combined.append(rid)
    suggested: str | None = None
    if not active and isinstance(last_request, dict):
        rid = last_request.get("request_id")
        if isinstance(rid, str) and REQUEST_ID_RE.match(rid):
            suggested = rid
    return {
        "active_requests": active,
        "active_requests_supported": active_present,
        "recent_requests": recent,
        "recent_requests_supported": recent_present,
        "requests": combined,
        "suggested_request": suggested,
    }


def build_control_payload(request_id: str, action: str) -> dict[str, str]:
    """Validate and build the ``POST /v1/control`` JSON body."""
    rid = validate_request_id(request_id)
    act = str(action or "").strip().lower()
    if act not in CONTROL_ACTIONS:
        raise ValueError(
            f"非法 control action: {action!r}（只允许 {', '.join(CONTROL_ACTIONS)}）"
        )
    return {"request_id": rid, "action": act}


def post_control(
    base: str,
    request_id: str,
    action: str,
    token: str,
    *,
    timeout: float = DEFAULT_HTTP_TIMEOUT_S,
) -> dict[str, Any]:
    """Send a control action; raise :class:`ControlUnsupported` on HTTP 404."""
    payload = build_control_payload(request_id, action)
    try:
        return _request_json(
            control_url(base),
            method="POST",
            payload=payload,
            token=token,
            timeout=timeout,
        )
    except HttpRequestError as exc:
        if exc.status == 404:
            raise ControlUnsupported(
                "daemon 不支持 /v1/control（HTTP 404），Pause/Resume/Cancel 已禁用"
            ) from exc
        raise ControlRequestError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Headless / list modes
# ---------------------------------------------------------------------------


def _meta_summary(meta: dict[str, Any] | None) -> dict[str, Any]:
    if not meta:
        return {"found": False}
    return {
        "found": True,
        "pid": meta.get("pid"),
        "host": meta.get("host"),
        "port": meta.get("port"),
        "started_at": meta.get("started_at"),
    }


def build_headless_report(
    *,
    state_dir: str | Path | None = None,
    base: str | None = None,
    token: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Validate configuration and URL construction without opening a window."""
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    meta = load_daemon_meta(resolved_state)
    report: dict[str, Any] = {
        "ok": False,
        "mode": "headless-check",
        "state_dir": str(resolved_state),
        "daemon_meta": _meta_summary(meta),
        "base": None,
        "token_present": False,
        "request_id": request_id,
        "request_id_placeholder": False,
        "sse_url": None,
        "control_url": None,
        "actions": list(CONTROL_ACTIONS),
        "problems": [],
    }
    problems: list[str] = report["problems"]
    try:
        connection = resolve_connection(resolved_state, base=base, token=token)
    except (TuneLabError, ValueError) as exc:
        problems.append(str(exc))
        return report

    report["base"] = connection.base
    report["token_present"] = bool(connection.token)
    report["control_url"] = control_url(connection.base)

    target = "<request-id>"
    report["request_id_placeholder"] = not bool(request_id)
    if request_id:
        try:
            target = validate_request_id(request_id)
        except ValueError as exc:
            problems.append(str(exc))
            target = "<request-id>"
            report["request_id_placeholder"] = True

    report["sse_url"] = redact_token(
        sse_url(connection.base, target, token=connection.token, after_seq=0)
    )
    report["ok"] = not problems
    return report


def run_headless_check(
    *,
    state_dir: str | Path | None = None,
    base: str | None = None,
    token: str | None = None,
    request_id: str | None = None,
) -> int:
    report = build_headless_report(
        state_dir=state_dir, base=base, token=token, request_id=request_id
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report.get("ok") else 1


def run_list(
    *,
    state_dir: str | Path | None = None,
    base: str | None = None,
    token: str | None = None,
) -> int:
    """Print ``/v1/status`` capabilities and active request ids as JSON."""
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    try:
        connection = resolve_connection(resolved_state, base=base, token=token)
    except (TuneLabError, ValueError) as exc:
        print(
            json.dumps(
                {"ok": False, "mode": "list", "error": str(exc)},
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 1
    try:
        status = fetch_status(connection.base, connection.token)
    except HttpRequestError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "mode": "list",
                    "base": connection.base,
                    "error": str(exc),
                    "status": exc.status,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 1
    last_request = load_last_request(connection.state_dir)
    discovered = discover_requests(status, last_request)
    report = {
        "ok": True,
        "mode": "list",
        "base": connection.base,
        "event_stream": bool(status.get("event_stream", False)),
        "event_stream_version": status.get("event_stream_version"),
        "active_requests": discovered["active_requests"],
        "active_requests_supported": discovered["active_requests_supported"],
        "recent_requests": discovered["recent_requests"],
        "recent_requests_supported": discovered["recent_requests_supported"],
        "requests": discovered["requests"],
        "last_request": last_request,
        "suggested_request": discovered["suggested_request"],
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


# ---------------------------------------------------------------------------
# Tkinter UI
# ---------------------------------------------------------------------------


def _clock_from_ts(ts: Any) -> str | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%H:%M:%S.%f")[:-3]


def format_event(event: dict[str, Any]) -> str:
    """One-line, human-readable rendering of an SSE event."""
    clock = _clock_from_ts(event.get("ts")) or time.strftime("%H:%M:%S")
    kind = str(event.get("event") or "?")
    seq = event.get("seq")
    data = event.get("data")
    if kind in ("progress", "log") and isinstance(data, dict) and "line" in data:
        detail = str(data.get("line"))
    elif data is None:
        detail = ""
    else:
        detail = json.dumps(data, ensure_ascii=False, sort_keys=True)
    head = f"{clock} {kind:<8}"
    if seq is not None:
        head += f" #{seq}"
    return f"{head}  {detail}".rstrip()


class TuneLabApp:
    """Small Tkinter app: SSE log + connection state + control buttons."""

    def __init__(self, root: Any, connection: Connection, request_id: str | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._ttk = ttk
        self.root = root
        self.connection = connection
        self.queue: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.stop_event = threading.Event()
        self.session = 0
        self.request_id: str | None = None
        self.reader_thread: threading.Thread | None = None
        self.connected = False
        self.finished = False
        self.control_supported = True
        self.control_busy = False
        self.request_var = tk.StringVar(value=request_id or "")
        self.status_var = tk.StringVar(value="idle")
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(UI_POLL_MS, self._drain_queue)
        if request_id:
            self.connect(request_id)
        else:
            self._append_raw("Choose an active request, then click Connect.")
            self.refresh_requests()

    # -- construction ---------------------------------------------------
    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk
        self.root.title("Tune Lab - vision_cli event stream")
        self.root.geometry("940x560")
        self.root.minsize(720, 420)

        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)

        top = ttk.Frame(outer)
        top.pack(fill="x")
        ttk.Label(top, text="Request:").pack(side="left")
        self.request_combo = ttk.Combobox(
            top, textvariable=self.request_var, width=46
        )
        self.request_combo.pack(side="left", padx=(6, 6))
        self.request_combo.bind("<Return>", lambda _event: self.connect())
        self.connect_btn = ttk.Button(top, text="Connect", command=self.connect)
        self.connect_btn.pack(side="left", padx=(0, 4))
        self.refresh_btn = ttk.Button(top, text="Refresh", command=self.refresh_requests)
        self.refresh_btn.pack(side="left")

        controls = ttk.Frame(outer)
        controls.pack(fill="x", pady=(8, 6))
        self.pause_btn = ttk.Button(
            controls, text="Pause", command=lambda: self.send_control("pause")
        )
        self.pause_btn.pack(side="left")
        self.resume_btn = ttk.Button(
            controls, text="Resume", command=lambda: self.send_control("resume")
        )
        self.resume_btn.pack(side="left", padx=4)
        self.cancel_btn = ttk.Button(
            controls, text="Cancel", command=lambda: self.send_control("cancel")
        )
        self.cancel_btn.pack(side="left")
        ttk.Label(
            controls,
            text="Control needs a daemon with POST /v1/control",
        ).pack(side="left", padx=(12, 0))

        log_frame = ttk.Frame(outer)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_frame,
            wrap="none",
            state="disabled",
            font=("Consolas", 10),
            background="#111820",
            foreground="#dbe7f3",
            insertbackground="#dbe7f3",
        )
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

        self.status_label = ttk.Label(
            outer,
            textvariable=self.status_var,
            anchor="w",
            relief="sunken",
            padding=(6, 3),
        )
        self.status_label.pack(fill="x", pady=(6, 0))
        self._set_controls_enabled(False)

    # -- logging / status ----------------------------------------------
    def _append_raw(self, text: str) -> None:
        clock = time.strftime("%H:%M:%S")
        self._append_line(clock, text)

    def _append_line(self, clock: str, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", f"[{clock}] {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _append_event(self, event: dict[str, Any]) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", f"{format_event(event)}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_status(self, state: str) -> None:
        rid = self.request_id or "-"
        self.status_var.set(f"request: {rid} | {state}")

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled and self.control_supported and not self.finished else "disabled"
        for button in (self.pause_btn, self.resume_btn, self.cancel_btn):
            button.configure(state=state)

    # -- queue plumbing -------------------------------------------------
    def _put(self, item: tuple[Any, ...]) -> None:
        self.queue.put(item)

    def _drain_queue(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                session = item[1]
                if session is not None and session != self.session:
                    continue
                if kind == "event":
                    self._handle_event(item[2])
                elif kind == "state":
                    text = str(item[2])
                    self._set_status(text)
                    self._append_raw(f"-- {text}")
                elif kind == "requests":
                    self._handle_requests(*item[2:])
                elif kind == "requests_error":
                    self._append_raw(f"status request failed: {item[2]}")
                elif kind == "control_ok":
                    self.control_busy = False
                    self._set_controls_enabled(True)
                    self._append_raw(f"control {item[2]} ok: {json.dumps(item[3], ensure_ascii=False)}")
                elif kind == "control_unsupported":
                    self.control_busy = False
                    self.control_supported = False
                    self._set_controls_enabled(False)
                    self._append_raw(str(item[2]))
                elif kind == "control_error":
                    self.control_busy = False
                    self._set_controls_enabled(True)
                    self._append_raw(f"control {item[2]} failed: {item[3]}")
                elif kind == "fatal":
                    self._append_raw(str(item[2]))
        except queue.Empty:
            pass
        finally:
            self.root.after(UI_POLL_MS, self._drain_queue)

    def _handle_event(self, event: dict[str, Any]) -> None:
        self.connected = True
        self._append_event(event)
        seq = event.get("seq")
        kind = event.get("event")
        if kind == "done":
            self.finished = True
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            self._set_status(f"done | ok={data.get('ok')} | seq {seq}")
            self._set_controls_enabled(False)
        else:
            self._set_status(f"connected | seq {seq}")

    def _handle_requests(
        self,
        request_ids: list[str],
        event_stream: bool,
        version: Any,
        field_present: bool,
        active_ids: list[str] | None = None,
        recent_ids: list[str] | None = None,
        suggested: str | None = None,
    ) -> None:
        self.request_combo.configure(values=request_ids)
        cap = f"event_stream={str(bool(event_stream)).lower()}"
        if version is not None:
            cap += f" v{version}"
        self._append_raw(f"daemon status: {cap}")
        if active_ids:
            self._append_raw("Active requests: " + ", ".join(active_ids))
        if recent_ids:
            self._append_raw("Recent requests (within TTL): " + ", ".join(recent_ids))
        if suggested and not self.request_var.get().strip():
            self.request_var.set(suggested)
            self._append_raw(f"Defaulting to last request: {suggested}")
        if request_ids:
            if not event_stream:
                self._append_raw("daemon does not advertise event_stream; trying SSE anyway.")
            return
        if field_present:
            self._append_raw("No active or recent requests.")
        else:
            self._append_raw(
                "Older daemon: /v1/status has no active_requests; type a request id manually."
            )
        self._append_raw(
            "Start a streaming run, e.g.: python -m vision_cli algo live-tune ... --progress"
        )

    # -- actions --------------------------------------------------------
    def connect(self, request_id: str | None = None) -> None:
        rid_text = request_id if isinstance(request_id, str) and request_id else self.request_var.get()
        try:
            rid = validate_request_id(rid_text)
        except ValueError as exc:
            self._append_raw(f"invalid request id: {exc}")
            self._set_status("invalid request id")
            return

        self.session += 1
        session = self.session
        old_stop = self.stop_event
        old_stop.set()
        stop = threading.Event()
        self.stop_event = stop

        self.request_id = rid
        self.request_var.set(rid)
        self.connected = False
        self.finished = False
        self.control_supported = True
        self.control_busy = False
        self._set_controls_enabled(True)
        self._set_status("connecting")
        self._append_raw(f"Connecting SSE for request {rid} at {self.connection.base}")
        self.reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(session, rid, stop),
            name=f"tune-lab-sse-{rid}",
            daemon=True,
        )
        self.reader_thread.start()

    def refresh_requests(self) -> None:
        self._append_raw("Refreshing /v1/status ...")
        threading.Thread(target=self._requests_worker, daemon=True).start()

    def _requests_worker(self) -> None:
        try:
            status = fetch_status(self.connection.base, self.connection.token)
            last_request = load_last_request(self.connection.state_dir)
            discovered = discover_requests(status, last_request)
            self._put(
                (
                    "requests",
                    None,
                    discovered["requests"],
                    bool(status.get("event_stream", False)),
                    status.get("event_stream_version"),
                    discovered["active_requests_supported"],
                    discovered["active_requests"],
                    discovered["recent_requests"],
                    discovered["suggested_request"],
                )
            )
        except HttpRequestError as exc:
            self._put(("requests_error", None, str(exc)))

    def send_control(self, action: str) -> None:
        if not self.request_id:
            self._append_raw("control: connect to a request first")
            return
        if not self.control_supported:
            self._append_raw("control: unsupported by this daemon")
            return
        if self.control_busy or self.finished:
            return
        self.control_busy = True
        self._set_controls_enabled(False)
        self._append_raw(f"POST /v1/control action={action}")
        threading.Thread(
            target=self._control_worker,
            args=(self.session, self.request_id, action),
            daemon=True,
        ).start()

    def _control_worker(self, session: int, request_id: str, action: str) -> None:
        try:
            response = post_control(
                self.connection.base,
                request_id,
                action,
                self.connection.token,
            )
            self._put(("control_ok", session, action, response))
        except ControlUnsupported as exc:
            self._put(("control_unsupported", session, str(exc)))
        except (ControlRequestError, ValueError) as exc:
            self._put(("control_error", session, action, str(exc)))

    # -- SSE reader -----------------------------------------------------
    def _reader_loop(self, session: int, request_id: str, stop: threading.Event) -> None:
        after_seq = 0
        not_found = 0
        gap_retries = 0
        while not stop.is_set():
            if after_seq:
                self._put(("state", session, f"reconnecting after seq {after_seq}"))
            url = sse_url(self.connection.base, request_id, after_seq=after_seq)
            try:
                stream = iter_sse_events(
                    url,
                    token=self.connection.token,
                    timeout=DEFAULT_SSE_TIMEOUT_S,
                    stop_event=stop,
                )
                broke_for_gap = False
                for event in stream:
                    if stop.is_set():
                        return
                    seq = event.get("seq")
                    if isinstance(seq, int):
                        if seq <= after_seq:
                            continue
                        if after_seq and seq > after_seq + 1 and gap_retries < 2:
                            gap_retries += 1
                            self._put(
                                (
                                    "state",
                                    session,
                                    f"sequence gap {after_seq} -> {seq}; replaying",
                                )
                            )
                            broke_for_gap = True
                            break
                        if seq == after_seq + 1:
                            gap_retries = 0
                        after_seq = seq
                    not_found = 0
                    self._put(("event", session, event))
                    if event.get("event") == "done":
                        return
                if broke_for_gap:
                    pass
                elif stop.is_set():
                    return
                else:
                    self._put(
                        ("state", session, f"stream closed; reconnecting after seq {after_seq}")
                    )
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    raw = exc.read().decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(raw)
                        detail = str(parsed.get("error") or raw) if isinstance(parsed, dict) else raw
                    except ValueError:
                        detail = raw
                except OSError:
                    detail = ""
                if exc.code == 401:
                    self._put(("state", session, "error: token rejected (401)"))
                    self._put(("fatal", session, "SSE stopped: check --token / daemon metadata."))
                    return
                if exc.code == 400:
                    self._put(("state", session, f"error: HTTP 400 {detail}".rstrip()))
                    self._put(("fatal", session, "SSE stopped: invalid request id."))
                    return
                if exc.code == 404:
                    not_found += 1
                    if not_found >= NOT_FOUND_RETRIES:
                        self._put(
                            (
                                "state",
                                session,
                                "error: unknown/expired request id or SSE unsupported",
                            )
                        )
                        self._put(
                            (
                                "fatal",
                                session,
                                "SSE stopped after repeated HTTP 404; run --list to find active requests.",
                            )
                        )
                        return
                    self._put(
                        (
                            "state",
                            session,
                            f"waiting for request (404, retry {not_found}/{NOT_FOUND_RETRIES})",
                        )
                    )
                else:
                    self._put(
                        ("state", session, f"HTTP {exc.code}: {detail or exc.reason}; retrying")
                    )
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                if stop.is_set():
                    return
                self._put(("state", session, f"connection lost: {exc}; retrying"))
            if stop.wait(RETRY_DELAY_S):
                return

    # -- shutdown -------------------------------------------------------
    def close(self) -> None:
        self.stop_event.set()
        try:
            self.root.destroy()
        except Exception:
            pass


def run_gui(
    *,
    state_dir: str | Path | None = None,
    base: str | None = None,
    token: str | None = None,
    request_id: str | None = None,
) -> int:
    try:
        connection = resolve_connection(state_dir, base=base, token=token)
    except (TuneLabError, ValueError) as exc:
        print(f"Tune Lab: {exc}", file=sys.stderr)
        return 2
    if request_id:
        try:
            validate_request_id(request_id)
        except ValueError as exc:
            print(f"Tune Lab: {exc}", file=sys.stderr)
            return 2
    try:
        import tkinter as tk
    except Exception as exc:  # pragma: no cover - platform specific
        print(f"Tune Lab: tkinter unavailable: {exc}", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except Exception as exc:  # pragma: no cover - headless environment
        print(f"Tune Lab: cannot open Tk window: {exc}", file=sys.stderr)
        return 2
    app = TuneLabApp(root, connection, request_id=request_id)
    root.mainloop()
    app.close()
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Minimal real-time Tune Lab client for the vision_cli daemon (SSE)."
    )
    parser.add_argument(
        "--state-dir",
        help="State directory containing daemon/vcli_daemon.json (default: repo .state or VISION_STATE_DIR).",
    )
    parser.add_argument("--base", help="Daemon base URL, e.g. http://127.0.0.1:62688.")
    parser.add_argument("--token", help="X-VCLI-Token value (default: read from daemon metadata).")
    parser.add_argument("--request-id", help="Request id to stream.")
    parser.add_argument(
        "--headless-check",
        action="store_true",
        help="Validate configuration/URLs without opening a window; print JSON.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print /v1/status active requests and event_stream capability as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.headless_check:
        return run_headless_check(
            state_dir=args.state_dir,
            base=args.base,
            token=args.token,
            request_id=args.request_id,
        )
    if args.list:
        return run_list(state_dir=args.state_dir, base=args.base, token=args.token)
    return run_gui(
        state_dir=args.state_dir,
        base=args.base,
        token=args.token,
        request_id=args.request_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
