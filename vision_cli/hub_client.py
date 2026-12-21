"""HTTP/OpenAPI client and credential store for D:\\hub private repository & knowledge server."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .config import RuntimeConfig
from .errors import CliError, ConflictError, RuntimeFailure, UsageError, ValidationError
from .xml_store import atomic_write_bytes

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
MAX_COMMIT_CHANGES_BATCH = 100
# Budget the complete UTF-8 JSON body, not decoded blob sizes. Match the official
# Hub application JSON body limit (1 MiB); the server rejects any larger request
# with 413 PAYLOAD_TOO_LARGE. This is still not a negotiated capability of every
# Hub/proxy, so callers may lower it via HubClient(max_commit_request_bytes=...).
MAX_COMMIT_REQUEST_BYTES = 1024 * 1024
MAX_REST_BLOB_BYTES = 2 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
_ORIGINAL_URLOPEN = urllib.request.urlopen
_SSL_CONTEXT = ssl.create_default_context()
_TRANSFER_BLOCK_BYTES = 256 * 1024


def hub_dir(cfg: RuntimeConfig) -> Path:
    return (cfg.state_dir / "hub").resolve()


def hub_config_path(cfg: RuntimeConfig) -> Path:
    return hub_dir(cfg) / "config.json"


def hub_runner_config_path(cfg: RuntimeConfig) -> Path:
    return hub_dir(cfg) / "runner.json"


def normalize_server_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise UsageError("Hub 服务地址不能为空（需通过 --server、HUB_URL 或 hub auth 配置）")
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UsageError(f"非法 Hub 服务地址: {url!r}")
    base_path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, base_path, "", ""))


def mask_token(token: str | None) -> str | None:
    if not token:
        return None
    s = str(token)
    if len(s) <= 12:
        return "***"
    return f"{s[:10]}...{s[-4:]}"


def infer_token_type(token: str | None) -> str | None:
    if not token:
        return None
    s = str(token)
    if s.startswith("hub_agent_"):
        return "agent"
    if s.startswith("hub_runner_"):
        return "runner"
    return "user"


def is_uuid(value: str) -> bool:
    return bool(_UUID_RE.match(str(value or "").strip()))


@dataclass(frozen=True)
class HubSettings:
    server_url: str | None = None
    token: str | None = None
    token_type: str | None = None
    username: str | None = None
    expires_at: str | None = None
    default_project_id: str | None = None
    default_project_slug: str | None = None
    deps_repo_id: str | None = None
    index_repo_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_url": self.server_url,
            "token": self.token,
            "token_type": self.token_type,
            "username": self.username,
            "expires_at": self.expires_at,
            "default_project_id": self.default_project_id,
            "default_project_slug": self.default_project_slug,
            "deps_repo_id": self.deps_repo_id,
            "index_repo_id": self.index_repo_id,
        }

    def public_summary(self, *, config_path: Path | None = None) -> dict[str, Any]:
        return {
            "configured": bool(self.server_url),
            "authenticated": bool(self.server_url and self.token),
            "server_url": self.server_url,
            "token_masked": mask_token(self.token),
            "token_type": self.token_type or infer_token_type(self.token),
            "username": self.username,
            "expires_at": self.expires_at,
            "default_project_id": self.default_project_id,
            "default_project_slug": self.default_project_slug,
            "deps_repo_id": self.deps_repo_id,
            "index_repo_id": self.index_repo_id,
            "config_path": str(config_path) if config_path else None,
        }


def load_hub_settings(
    cfg: RuntimeConfig,
    *,
    server_override: str | None = None,
    token_override: str | None = None,
) -> HubSettings:
    path = hub_config_path(cfg)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}

    raw_url = server_override or os.environ.get("HUB_URL") or raw.get("server_url")
    server_url = normalize_server_url(str(raw_url)) if raw_url else None
    token = token_override or os.environ.get("HUB_TOKEN") or raw.get("token")
    token_str = str(token).strip() if token else None
    ttype = infer_token_type(token_str) or (str(raw.get("token_type")) if raw.get("token_type") else None)

    return HubSettings(
        server_url=server_url,
        token=token_str,
        token_type=ttype,
        username=str(raw["username"]) if raw.get("username") else None,
        expires_at=str(raw["expires_at"]) if raw.get("expires_at") else None,
        default_project_id=str(raw["default_project_id"]) if raw.get("default_project_id") else None,
        default_project_slug=str(raw["default_project_slug"]) if raw.get("default_project_slug") else None,
        deps_repo_id=str(raw["deps_repo_id"]) if raw.get("deps_repo_id") else None,
        index_repo_id=str(raw["index_repo_id"]) if raw.get("index_repo_id") else None,
    )


def save_hub_settings(cfg: RuntimeConfig, settings: HubSettings) -> Path:
    path = hub_config_path(cfg)
    payload = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2) + "\n"
    atomic_write_bytes(path, payload.encode("utf-8"))
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


@dataclass(frozen=True)
class RunnerSettings:
    server_url: str | None = None
    runner_id: str | None = None
    name: str | None = None
    token: str | None = None
    platform: str = ""
    labels: Mapping[str, str] | None = None
    device_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_url": self.server_url,
            "runner_id": self.runner_id,
            "name": self.name,
            "token": self.token,
            "platform": self.platform,
            "labels": dict(self.labels or {}),
            "device_id": self.device_id,
        }

    def public_summary(self, *, config_path: Path | None = None) -> dict[str, Any]:
        return {
            "configured": bool(self.server_url and self.token),
            "server_url": self.server_url,
            "runner_id": self.runner_id,
            "name": self.name,
            "token_masked": mask_token(self.token),
            "platform": self.platform,
            "labels": dict(self.labels or {}),
            "device_id": self.device_id,
            "config_path": str(config_path) if config_path else None,
        }


def load_runner_settings(
    cfg: RuntimeConfig,
    *,
    server_override: str | None = None,
    token_override: str | None = None,
) -> RunnerSettings:
    path = hub_runner_config_path(cfg)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}

    hub_cfg = load_hub_settings(cfg)
    raw_url = server_override or os.environ.get("HUB_URL") or raw.get("server_url") or hub_cfg.server_url
    server_url = normalize_server_url(str(raw_url)) if raw_url else None
    token = token_override or os.environ.get("HUB_RUNNER_TOKEN") or raw.get("token")
    token_str = str(token).strip() if token else None
    labels_raw = raw.get("labels")
    labels = {str(k): str(v) for k, v in labels_raw.items()} if isinstance(labels_raw, dict) else {}

    return RunnerSettings(
        server_url=server_url,
        runner_id=str(raw["runner_id"]) if raw.get("runner_id") else None,
        name=str(raw["name"]) if raw.get("name") else None,
        token=token_str,
        platform=str(raw.get("platform") or ""),
        labels=labels,
        device_id=str(os.environ.get("HUB_RUNNER_DEVICE_ID") or raw.get("device_id") or "").strip() or None,
    )


def save_runner_settings(cfg: RuntimeConfig, settings: RunnerSettings) -> Path:
    path = hub_runner_config_path(cfg)
    payload = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2) + "\n"
    atomic_write_bytes(path, payload.encode("utf-8"))
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


class HubClient:
    """Thin synchronous HTTP client over Hub OpenAPI v0.8.0 (`/api/v1/*`)."""

    def __init__(
        self,
        server_url: str,
        *,
        token: str | None = None,
        timeout: float = 30.0,
        max_commit_request_bytes: int = MAX_COMMIT_REQUEST_BYTES,
        runner_device_id: str | None = None,
    ) -> None:
        self.server_url = normalize_server_url(server_url)
        self.token = token.strip() if token else None
        self.runner_device_id = runner_device_id.strip() if runner_device_id else None
        self.timeout = max(1.0, float(timeout))
        if isinstance(max_commit_request_bytes, bool) or not isinstance(max_commit_request_bytes, int) or max_commit_request_bytes < 1:
            raise UsageError("max_commit_request_bytes 必须是正整数字节数")
        self.max_commit_request_bytes = max_commit_request_bytes
        self._local = threading.local()
        self._connections: set[http.client.HTTPConnection] = set()
        self._connections_lock = threading.Lock()
        self._supports_streaming_transfer = True

    def close(self) -> None:
        """Close all pooled keep-alive connections held by this client."""
        with self._connections_lock:
            connections = list(self._connections)
            self._connections.clear()
        for connection in connections:
            try:
                connection.close()
            except OSError:
                pass
        self._local = threading.local()

    def __enter__(self) -> "HubClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _drop_connection(self, key: tuple[str, str, int],
                         connection: http.client.HTTPConnection) -> None:
        connections = getattr(self._local, "connections", None)
        if isinstance(connections, dict):
            connections.pop(key, None)
        with self._connections_lock:
            self._connections.discard(connection)
        try:
            connection.close()
        except OSError:
            pass

    def _get_connection(self, scheme: str, host: str, port: int,
                        timeout: float) -> tuple[tuple[str, str, int], http.client.HTTPConnection]:
        key = (scheme, host, port)
        connections = getattr(self._local, "connections", None)
        if not isinstance(connections, dict):
            connections = {}
            self._local.connections = connections
        connection = connections.get(key)
        if connection is None:
            if scheme == "https":
                connection = http.client.HTTPSConnection(
                    host, port, timeout=timeout, context=_SSL_CONTEXT
                )
            else:
                connection = http.client.HTTPConnection(host, port, timeout=timeout)
            connections[key] = connection
            with self._connections_lock:
                self._connections.add(connection)
        else:
            connection.timeout = timeout
            if connection.sock is not None:
                try:
                    connection.sock.settimeout(timeout)
                except OSError:
                    pass
        return key, connection

    def _perform(
        self,
        method: str,
        url: str,
        *,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        writer: Any = None,
        progress: Any = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Send one HTTP request, reusing a per-thread keep-alive connection.

        If a caller/test replaces ``urllib.request.urlopen`` we keep the legacy
        path so injected transport failures remain observable.
        """
        request_timeout = max(1.0, float(timeout if timeout is not None else self.timeout))
        request_headers = dict(headers or {})
        if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
            data: bytes | None
            if body is None:
                data = None
            elif isinstance(body, (bytes, bytearray)):
                data = bytes(body)
            else:
                data = b"".join(body)
            request = urllib.request.Request(
                url, data=data, headers=request_headers, method=method.upper()
            )
            with urllib.request.urlopen(request, timeout=request_timeout) as response:
                raw = response.read()
                if writer is not None:
                    writer(raw)
                    if progress is not None and raw:
                        progress(len(raw))
                    raw = b""
                return response.status, dict(response.headers.items()), raw

        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise urllib.error.URLError(f"Unsupported Hub URL: {url}")
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        if "Accept-Encoding" not in request_headers:
            request_headers["Accept-Encoding"] = "identity"

        method_upper = method.upper()
        retry_safe = method_upper in ("GET", "HEAD", "OPTIONS")
        last_error: Exception | None = None
        for attempt in range(2 if retry_safe else 1):
            key, connection = self._get_connection(scheme, host, port, request_timeout)
            reused = connection.sock is not None
            wrote_any = False
            try:
                connection.request(method_upper, target, body=body, headers=request_headers)
                response = connection.getresponse()
                status = int(response.status)
                response_headers = {name: value for name, value in response.getheaders()}
                if status >= 400 or writer is None:
                    raw = response.read()
                    if writer is not None and status < 400:
                        writer(raw)
                        if progress is not None and raw:
                            progress(len(raw))
                        raw = b""
                else:
                    chunks: list[bytes] = []
                    while True:
                        block = response.read(_TRANSFER_BLOCK_BYTES)
                        if not block:
                            break
                        wrote_any = True
                        writer(block)
                        if progress is not None:
                            progress(len(block))
                    raw = b"".join(chunks)
                if response.will_close:
                    self._drop_connection(key, connection)
                return status, response_headers, raw
            except (http.client.RemoteDisconnected, ConnectionResetError,
                    BrokenPipeError, http.client.CannotSendRequest,
                    http.client.ResponseNotReady, http.client.BadStatusLine) as exc:
                last_error = exc
                self._drop_connection(key, connection)
                if retry_safe and attempt == 0 and not wrote_any:
                    continue
                raise
            except (http.client.HTTPException, OSError, TimeoutError, socket.timeout) as exc:
                last_error = exc
                self._drop_connection(key, connection)
                if retry_safe and attempt == 0 and not wrote_any and reused:
                    continue
                raise
        if last_error is not None:
            raise last_error
        raise RuntimeError("Hub request failed without a response")  # pragma: no cover

    @staticmethod
    def json_bytes(payload: Any) -> bytes:
        """The shared serializer for planning and sending JSON request bodies."""
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    @classmethod
    def from_config(
        cls,
        cfg: RuntimeConfig,
        *,
        server: str | None = None,
        token: str | None = None,
        require_auth: bool = True,
        timeout: float = 30.0,
    ) -> "HubClient":
        settings = load_hub_settings(cfg, server_override=server, token_override=token)
        if not settings.server_url:
            raise UsageError("尚未配置 Hub 服务地址，请先运行 `hub auth --server <url> ... --apply` 或设置 HUB_URL")
        if require_auth and not settings.token:
            raise UsageError("尚未配置 Hub 认证令牌，请先运行 `hub auth ... --apply` 或设置 HUB_TOKEN")
        return cls(settings.server_url, token=settings.token, timeout=timeout)

    def _build_url(self, path: str, query: Mapping[str, Any] | None = None) -> str:
        clean_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.server_url}{clean_path}"
        if query:
            pairs = [(k, str(v)) for k, v in query.items() if v is not None and str(v) != ""]
            if pairs:
                url = f"{url}?{urllib.parse.urlencode(pairs)}"
        return url

    def _raise_http_error(self, status: int, body_bytes: bytes, path: str) -> None:
        text = body_bytes.decode("utf-8", errors="replace").strip()
        hub_code: str | None = None
        hub_msg: str | None = None
        req_id: str | None = None
        details: dict[str, Any] = {"http_status": status, "path": path}

        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    err = parsed["error"]
                    hub_code = str(err.get("code") or "") or None
                    hub_msg = str(err.get("message") or "") or None
                    req_id = str(err.get("request_id") or "") or None
                    if isinstance(err.get("details"), dict):
                        details["hub_details"] = err["details"]
            except ValueError:
                pass

        if req_id:
            details["request_id"] = req_id
        msg = hub_msg or text or f"Hub 请求失败 (HTTP {status})"
        if hub_code:
            msg = f"[{hub_code}] {msg}"
        if req_id:
            msg = f"{msg} (request_id={req_id})"

        code = f"HUB_{hub_code}" if hub_code else f"HUB_HTTP_{status}"
        if status in (409, 412, 428):
            raise ConflictError(msg, code=code, source="hub", details=details)
        if status in (400, 413, 415, 422):
            raise ValidationError(msg, code=code, source="hub", details=details)
        if status == 404:
            raise UsageError(msg, code=code, source="hub", details=details)
        if status in (401, 403):
            raise RuntimeFailure(msg, code=code, source="hub", retryable=False, details=details)
        retryable = status in (429, 500, 502, 503, 504)
        raise RuntimeFailure(msg, code=code, source="hub", retryable=retryable, details=details)

    def request_raw(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, Mapping[str, str], bytes]:
        url = self._build_url(path, query)
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        if auth and self.token and "Authorization" not in req_headers:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if (auth and self.runner_device_id and path.startswith("/api/v1/runner/")
                and "X-Runner-Device-Id" not in req_headers):
            req_headers["X-Runner-Device-Id"] = self.runner_device_id

        try:
            status, response_headers, raw = self._perform(
                method, url, body=body, headers=req_headers, timeout=self.timeout
            )
            if status >= 400:
                self._raise_http_error(status, raw, path)
            return status, response_headers, raw
        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            self._raise_http_error(exc.code, err_body, path)
            raise  # pragma: no cover
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
            # ``http.client.HTTPException`` covers truncated/partial response
            # bodies (``IncompleteRead``) and malformed status lines. They are
            # transport-level failures: retryable and never a typed Hub verdict.
            raise RuntimeFailure(
                f"无法连接 Hub ({self.server_url}): {exc}",
                code="HUB_UNREACHABLE",
                source="hub",
                retryable=True,
                details={"server_url": self.server_url, "path": path},
            ) from exc

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        payload: Any = None,
        headers: Mapping[str, str] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        req_headers = dict(headers or {})
        body_bytes: bytes | None = None
        if payload is not None:
            req_headers.setdefault("Content-Type", "application/json")
            body_bytes = self.json_bytes(payload)

        status, _, raw = self.request_raw(
            method,
            path,
            query=query,
            body=body_bytes,
            headers=req_headers,
            auth=auth,
        )
        if not raw:
            return {"status": status}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(
                f"Hub 返回非 JSON 响应 ({path}): {exc}",
                code="HUB_BAD_RESPONSE",
                source="hub",
                details={"path": path, "status": status},
            ) from exc
        if not isinstance(parsed, dict):
            raise RuntimeFailure(
                f"Hub 响应根节点必须是 JSON 对象 ({path})",
                code="HUB_BAD_RESPONSE",
                source="hub",
            )
        return parsed

    # ---- Health & Auth ----

    def health(self) -> dict[str, Any]:
        live = self.request_json("GET", "/health/live", auth=False)
        ready = self.request_json("GET", "/health/ready", auth=False)
        return {"live": live, "ready": ready}

    def login(self, username: str, password: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/api/v1/auth/login",
            payload={"username": username, "password": password},
            auth=False,
        )

    def whoami(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/me")

    # ---- Projects & Repositories ----

    def list_projects(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json("GET", "/api/v1/projects", query={"limit": 200, "cursor": cursor})
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def list_repositories(self, project_id: str, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/projects/{project_id}/repositories",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def get_repository(self, repo_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/repositories/{repo_id}")

    def create_repository(
        self,
        project_id: str,
        *,
        slug: str,
        name: str,
        description: str = "",
        default_branch: str = "main",
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/projects/{project_id}/repositories",
            payload={
                "slug": slug,
                "name": name,
                "description": description,
                "default_branch": default_branch,
            },
        )

    def resolve_project(self, project_ref: str) -> dict[str, Any]:
        clean = str(project_ref or "").strip()
        if not clean:
            raise UsageError("Hub 工程标识不能为空")
        if is_uuid(clean):
            return self.request_json("GET", f"/api/v1/projects/{clean}")
        projects = self.list_projects()
        matches = [p for p in projects if p.get("slug") == clean or p.get("name") == clean]
        if not matches:
            raise UsageError(f"未在 Hub 中找到工程: {clean!r}")
        if len(matches) > 1:
            raise UsageError(f"Hub 工程名称不唯一 ({clean!r})，请改用 UUID 或 slug")
        return matches[0]

    def resolve_repository(self, repo_ref: str, *, project_ref: str | None = None) -> dict[str, Any]:
        clean = str(repo_ref or "").strip()
        if not clean:
            raise UsageError("Hub 仓库标识不能为空")
        if is_uuid(clean):
            return self.get_repository(clean)

        proj_filter = project_ref
        repo_slug = clean
        if "/" in clean:
            proj_filter, repo_slug = clean.split("/", 1)

        if proj_filter:
            proj = self.resolve_project(proj_filter)
            repos = self.list_repositories(str(proj["id"]))
            matches = [r for r in repos if r.get("slug") == repo_slug or r.get("name") == repo_slug]
            if not matches:
                raise UsageError(f"在工程 {proj.get('slug') or proj['id']} 中找不到仓库: {repo_slug!r}")
            if len(matches) > 1:
                raise UsageError(f"仓库名 {repo_slug!r} 不唯一，请使用仓库 UUID 或 slug")
            return matches[0]

        found: list[dict[str, Any]] = []
        for proj in self.list_projects():
            for r in self.list_repositories(str(proj["id"])):
                if r.get("slug") == repo_slug or r.get("name") == repo_slug:
                    found.append(r)
        if not found:
            raise UsageError(f"未在可访问工程中找到仓库: {clean!r}")
        if len(found) > 1:
            ids = ", ".join(f"{r.get('slug')}({r.get('id')})" for r in found[:5])
            raise UsageError(f"仓库名 {clean!r} 命中多个工程 ({ids})，请指定 --project-hub 或使用 <project_slug>/<repo_slug> 或 UUID")
        return found[0]

    # ---- Git History, Tree, Blobs & Commits ----

    def list_refs(self, repo_id: str) -> list[dict[str, Any]]:
        res = self.request_json("GET", f"/api/v1/repositories/{repo_id}/refs")
        items = res.get("items") or []
        return [x for x in items if isinstance(x, dict)]

    def create_ref(self, repo_id: str, *, name: str, oid: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/repositories/{repo_id}/refs",
            payload={"name": name, "oid": oid},
        )

    def get_tree(self, repo_id: str, *, ref: str | None = None, path: str = "") -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v1/repositories/{repo_id}/tree",
            query={"ref": ref, "path": path or None},
        )

    def walk_tree_blobs(self, repo_id: str, *, ref: str | None = None, root_path: str = "") -> list[dict[str, Any]]:
        """Recursively collect all blob entries under `root_path` at `ref`."""
        blobs: list[dict[str, Any]] = []
        stack = [root_path.strip("/")]
        visited: set[str] = set()
        while stack:
            cur = stack.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            listing = self.get_tree(repo_id, ref=ref, path=cur)
            for item in listing.get("items") or []:
                if not isinstance(item, dict):
                    continue
                kind = item.get("type")
                ipath = str(item.get("path") or "")
                if kind == "blob":
                    blobs.append(item)
                elif kind == "tree" and ipath:
                    stack.append(ipath)
        return blobs

    def get_blob_bytes(self, repo_id: str, oid: str) -> bytes:
        res = self.request_json("GET", f"/api/v1/repositories/{repo_id}/blobs/{oid}")
        enc = res.get("encoding")
        if enc != "base64":
            raise RuntimeFailure(f"不支持的 Hub blob 编码: {enc!r}", code="HUB_BAD_RESPONSE", source="hub")
        try:
            return base64.b64decode(str(res.get("content") or ""), validate=False)
        except Exception as exc:
            raise RuntimeFailure(f"解码 Hub blob 失败 ({oid}): {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc

    def plan_commit_changes(
        self,
        *,
        branch: str,
        expected_head_oid: str | None,
        message: str,
        changes: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Preflight every change without I/O; preserve order and reserve future CAS OIDs.

        Subsequent payloads contain a 40-character SHA-1 placeholder, replaced only
        by the preceding successful receipt. No file/change is split or truncated.
        """
        if not branch.startswith("refs/heads/"):
            raise UsageError(f"Hub 提交分支必须以 'refs/heads/' 开头: {branch!r}")
        if not changes:
            raise UsageError("changes 不能为空")

        def payload(batch: list[dict[str, Any]], head: str | None, msg: str) -> dict[str, Any]:
            return {"branch": branch, "expected_head_oid": head, "message": msg, "changes": batch}

        items = [dict(change) for change in changes]
        sizes = [len(self.json_bytes(change)) for change in items]
        # JSON uses ', ' between list elements; include the envelope, escaping,
        # UTF-8 path/message bytes and (already encoded) base64 content.
        single_size = len(self.json_bytes(payload([], expected_head_oid, message))) + sum(sizes) + 2 * (len(items) - 1)
        if len(items) <= MAX_COMMIT_CHANGES_BATCH and single_size <= self.max_commit_request_bytes:
            return [payload(items, expected_head_oid, message)]

        # At most one batch per change. Reserve the widest possible suffix while
        # packing so final numbering cannot push a request over the byte limit.
        suffix = f" ({len(items)}/{len(items)})"
        reserved_head = "0" * max(40, len(expected_head_oid or ""))
        overhead = len(self.json_bytes(payload([], reserved_head, message + suffix)))
        batches: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        current_size = overhead
        for change, size in zip(items, sizes):
            if overhead + size > self.max_commit_request_bytes:
                raise ValidationError(
                    f"Hub 单个变更的 JSON 请求超过 {self.max_commit_request_bytes} 字节预算: {change.get('path')}; "
                    "不能按字节切开文件，请使用附件/独立 blob 上传协议或提高服务端与客户端请求上限",
                    code="HUB_COMMIT_REQUEST_TOO_LARGE",
                    source="hub",
                    details={"path": change.get("path"), "request_bytes": overhead + size,
                             "max_request_bytes": self.max_commit_request_bytes},
                )
            addition = size + (2 if current else 0)
            if current and (len(current) >= MAX_COMMIT_CHANGES_BATCH or current_size + addition > self.max_commit_request_bytes):
                batches.append(current)
                current = []
                current_size = overhead
                addition = size
            current.append(change)
            current_size += addition
        if current:
            batches.append(current)
        return [payload(batch, expected_head_oid if idx == 0 else reserved_head,
                        f"{message} ({idx + 1}/{len(batches)})")
                for idx, batch in enumerate(batches)]

    def commit_changes(
        self,
        repo_id: str,
        *,
        branch: str,
        expected_head_oid: str | None,
        message: str,
        changes: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        batches = self.plan_commit_changes(branch=branch, expected_head_oid=expected_head_oid,
                                           message=message, changes=changes)
        receipts: list[dict[str, Any]] = []
        head_oid = expected_head_oid
        confirmed_changes = 0
        for idx, planned in enumerate(batches):
            payload = {**planned, "expected_head_oid": head_oid}
            try:
                receipt = self.request_json("POST", f"/api/v1/repositories/{repo_id}/commits", payload=payload)
                # A successful status without usable CAS evidence is an unknown
                # outcome, not permission to post the next batch with a null head.
                next_head = receipt.get("head_oid")
                commit_oid = receipt.get("commit_oid")
                if not (isinstance(next_head, str) and re.fullmatch(r"[0-9a-fA-F]{40}", next_head)
                        and isinstance(commit_oid, str) and re.fullmatch(r"[0-9a-fA-F]{40}", commit_oid)
                        and next_head == commit_oid):
                    raise RuntimeFailure("Hub 提交回执缺少一致的 SHA-1 head_oid/commit_oid",
                                         code="HUB_BAD_RESPONSE", source="hub")
            except CliError as exc:
                status = exc.details.get("http_status")
                rejected = isinstance(status, int) and 400 <= status < 500 and status not in (408,)
                exc.partial = bool(receipts) or not rejected
                exc.details["commit_progress"] = {
                    "repository_id": repo_id, "branch": branch,
                    "initial_expected_head_oid": expected_head_oid,
                    "last_confirmed_head_oid": head_oid,
                    "completed_batches": len(receipts), "total_batches": len(batches),
                    "confirmed_changes": confirmed_changes, "failed_batch": idx + 1,
                    "receipts": list(receipts),
                    "failed_batch_outcome": "rejected" if rejected else "unknown",
                    "recovery": "重新读取分支和文件树，再预览/应用剩余差异；不要盲重放 POST 或重置分支",
                }
                raise
            receipts.append(receipt)
            head_oid = next_head
            confirmed_changes += len(planned["changes"])
        return receipts

    # ---- Knowledge Base ----

    def knowledge_tree(self, repo_id: str, *, ref: str | None = None) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/repositories/{repo_id}/knowledge/tree", query={"ref": ref})

    def knowledge_page(
        self,
        repo_id: str,
        *,
        path: str,
        ref: str | None = None,
        oid: str | None = None,
    ) -> dict[str, Any]:
        if ref and oid:
            raise UsageError("knowledge_page 的 ref 与 oid 不能同时指定")
        return self.request_json(
            "GET",
            f"/api/v1/repositories/{repo_id}/knowledge/page",
            query={"path": path, "ref": ref, "oid": oid},
        )

    def knowledge_search(self, repo_id: str, *, query: str, limit: int = 20) -> dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            raise UsageError("知识检索关键词不能为空")
        return self.request_json(
            "GET",
            f"/api/v1/repositories/{repo_id}/knowledge/search",
            query={"q": q, "limit": limit},
        )

    def global_knowledge_search(self, *, query: str, limit: int = 20) -> dict[str, Any]:
        q = str(query or "").strip()
        if not q:
            raise UsageError("知识检索关键词不能为空")
        return self.request_json(
            "GET",
            "/api/v1/knowledge/search",
            query={"q": q, "limit": limit},
        )

    def knowledge_index_status(self, repo_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/repositories/{repo_id}/knowledge/index-status")

    def knowledge_reindex(self, repo_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/api/v1/repositories/{repo_id}/knowledge/reindex")

    # ---- Attachments ----

    def upload_attachment(
        self,
        repo_id: str,
        file_path: Path,
        *,
        display_name: str | None = None,
        content_type: str = "application/octet-stream",
        progress: Any = None,
    ) -> dict[str, Any]:
        src = Path(file_path).resolve()
        if not src.is_file():
            raise UsageError(f"待上传附件不存在: {src}")
        size = src.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise ValidationError(
                f"附件 {src.name} 大小 {size} 字节超过 Hub 100 MiB 上限",
                code="HUB_PAYLOAD_TOO_LARGE",
                source="hub",
            )
        fname = (display_name or src.name).strip()
        boundary = f"----vcliHubBoundary{uuid.uuid4().hex}"
        prefix = bytearray()

        def _add_text(name: str, val: str) -> None:
            prefix.extend(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{val}\r\n"
                ).encode("utf-8")
            )

        _add_text("kind", "attachment")
        _add_text("display_name", fname)
        safe_fname = fname.replace('"', "_")
        prefix.extend(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{safe_fname}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
        total_length = len(prefix) + size + len(suffix)

        def body_iter():
            yield bytes(prefix)
            with src.open("rb") as handle:
                while True:
                    block = handle.read(_TRANSFER_BLOCK_BYTES)
                    if not block:
                        break
                    yield block
                    if progress is not None:
                        progress(len(block))
            yield suffix
            if size == 0 and progress is not None:
                progress(0)

        url = self._build_url(f"/api/v1/repositories/{repo_id}/attachments")
        req_headers = {
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(total_length),
        }
        if self.token:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if self.runner_device_id:
            req_headers["X-Runner-Device-Id"] = self.runner_device_id
        try:
            status, _, resp_bytes = self._perform(
                "POST", url, body=body_iter(), headers=req_headers, timeout=self.timeout
            )
            if status >= 400:
                self._raise_http_error(
                    status, resp_bytes, f"/api/v1/repositories/{repo_id}/attachments"
                )
        except urllib.error.HTTPError as exc:
            err_body = exc.read()
            self._raise_http_error(
                exc.code, err_body, f"/api/v1/repositories/{repo_id}/attachments"
            )
            raise  # pragma: no cover
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
            raise RuntimeFailure(
                f"无法连接 Hub ({self.server_url}): {exc}",
                code="HUB_UNREACHABLE",
                source="hub",
                retryable=True,
                details={"server_url": self.server_url,
                         "path": f"/api/v1/repositories/{repo_id}/attachments"},
            ) from exc
        try:
            parsed = json.loads(resp_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(f"解析 Hub 上传响应失败: {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc
        if not isinstance(parsed, dict):
            raise RuntimeFailure("Hub 上传响应格式非法", code="HUB_BAD_RESPONSE", source="hub")
        return parsed

    def get_attachment(self, attachment_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/attachments/{attachment_id}")

    def download_attachment_bytes(self, attachment_id: str, *, expected_sha256: str | None = None) -> bytes:
        _, _, raw = self.request_raw(
            "GET",
            f"/api/v1/attachments/{attachment_id}/content",
            headers={"Accept": "*/*"},
        )
        if expected_sha256:
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != expected_sha256.lower():
                raise ValidationError(
                    f"附件 {attachment_id} SHA-256 校验失败: 预期 {expected_sha256}, 实际 {actual}",
                    code="HUB_CHECKSUM_MISMATCH",
                    source="hub",
                )
        return raw

    def download_attachment_to_file(
        self,
        attachment_id: str,
        dest_path: Path,
        *,
        expected_sha256: str | None = None,
        progress: Any = None,
    ) -> Path:
        """Stream one attachment to ``dest_path`` with atomic replace and hash verification."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest.name}.", suffix=".part", dir=str(dest.parent)
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        digest = hashlib.sha256()
        path = f"/api/v1/attachments/{attachment_id}/content"
        url = self._build_url(path)

        def writer(chunk: bytes) -> None:
            with tmp_path.open("ab") as out:
                out.write(chunk)
            digest.update(chunk)

        try:
            request_headers = {"Accept": "*/*"}
            if self.token:
                request_headers["Authorization"] = f"Bearer {self.token}"
            status, _, raw = self._perform(
                "GET", url, headers=request_headers, timeout=self.timeout,
                writer=writer, progress=progress,
            )
            if status >= 400:
                self._raise_http_error(status, raw, path)
            actual = digest.hexdigest().lower()
            if expected_sha256 and actual != expected_sha256.lower():
                raise ValidationError(
                    f"附件 {attachment_id} SHA-256 校验失败: 预期 {expected_sha256}, 实际 {actual}",
                    code="HUB_CHECKSUM_MISMATCH",
                    source="hub",
                )
            os.replace(tmp_path, dest)
            tmp_path = None  # type: ignore[assignment]
            return dest
        except urllib.error.HTTPError as exc:
            self._raise_http_error(exc.code, exc.read(), path)
            raise  # pragma: no cover
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError,
                http.client.HTTPException) as exc:
            raise RuntimeFailure(
                f"无法连接 Hub ({self.server_url}): {exc}",
                code="HUB_UNREACHABLE",
                source="hub",
                retryable=True,
                details={"server_url": self.server_url, "path": path},
            ) from exc
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ---- Plugin marketplace ----

    def list_plugin_market(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self.request_json(
            "GET",
            "/api/v1/plugins",
            query={"q": query, "category": category, "limit": limit, "cursor": cursor},
        )

    def get_market_plugin(self, plugin_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/plugins/{urllib.parse.quote(plugin_id, safe='')}")

    def get_market_plugin_version(self, plugin_id: str, version: str) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v1/plugins/{urllib.parse.quote(plugin_id, safe='')}/versions/"
            f"{urllib.parse.quote(version, safe='')}",
        )

    def publish_plugin_package(self, package: bytes) -> dict[str, Any]:
        status, _, raw = self.request_raw(
            "POST",
            "/api/v1/plugins",
            body=bytes(package),
            headers={"Content-Type": "application/zip", "Accept": "application/json"},
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(f"解析 Hub 插件发布响应失败: {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc
        if not isinstance(parsed, dict):
            raise RuntimeFailure("Hub 插件发布响应格式非法", code="HUB_BAD_RESPONSE", source="hub")
        return parsed

    def download_plugin_package(
        self,
        plugin_id: str,
        version: str,
        *,
        expected_sha256: str | None = None,
    ) -> bytes:
        path = (
            f"/api/v1/plugins/{urllib.parse.quote(plugin_id, safe='')}/versions/"
            f"{urllib.parse.quote(version, safe='')}/download"
        )
        _, _, raw = self.request_raw("GET", path, headers={"Accept": "*/*"})
        if expected_sha256:
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != expected_sha256.lower():
                raise ValidationError(
                    f"插件包 SHA-256 校验失败: 预期 {expected_sha256}, 实际 {actual}",
                    code="HUB_CHECKSUM_MISMATCH",
                    source="hub",
                )
        return raw

    def disable_market_plugin_version(self, plugin_id: str, version: str) -> None:
        self.request_raw(
            "DELETE",
            f"/api/v1/plugins/{urllib.parse.quote(plugin_id, safe='')}/versions/"
            f"{urllib.parse.quote(version, safe='')}",
        )

    # ---- Runner plugin marketplace / install requests ----

    def list_runner_plugins(
        self,
        *,
        query: str | None = None,
        category: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self.request_json(
            "GET",
            "/api/v1/runner/plugins",
            query={"q": query, "category": category, "limit": limit, "cursor": cursor},
        )

    def download_runner_plugin_package(
        self,
        plugin_id: str,
        version: str,
        *,
        expected_sha256: str | None = None,
    ) -> bytes:
        path = (
            f"/api/v1/runner/plugins/{urllib.parse.quote(plugin_id, safe='')}/versions/"
            f"{urllib.parse.quote(version, safe='')}/download"
        )
        _, headers, raw = self.request_raw("GET", path, headers={"Accept": "*/*"})
        actual = hashlib.sha256(raw).hexdigest().lower()
        header_sha = ""
        for key, value in headers.items():
            if str(key).lower() == "x-content-sha256":
                header_sha = str(value).strip().lower()
                break
        expected = (expected_sha256 or header_sha or "").strip().lower()
        if expected and actual != expected:
            raise ValidationError(
                f"插件包 SHA-256 校验失败: 预期 {expected}, 实际 {actual}",
                code="HUB_CHECKSUM_MISMATCH",
                source="hub",
            )
        return raw

    def claim_plugin_install_request(self) -> dict[str, Any] | None:
        status, _, raw = self.request_raw(
            "POST",
            "/api/v1/runner/plugin-installs/claim",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        if status == 204 or not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(f"解析插件安装任务失败: {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc
        return parsed if isinstance(parsed, dict) else None

    def finish_plugin_install_request(
        self,
        request_id: str,
        *,
        ok: bool,
        error: str = "",
        installed_version: str = "",
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/runner/plugin-installs/{urllib.parse.quote(request_id, safe='')}/result",
            payload={"ok": bool(ok), "error": error[:500], "installed_version": installed_version[:64]},
        )

    def install_runner_plugin(
        self,
        runner_id: str,
        *,
        plugin_id: str,
        version: str | None = None,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/runners/{urllib.parse.quote(runner_id, safe='')}/plugins/install",
            payload={"plugin_id": plugin_id, **({"version": version} if version else {})},
        )

    def list_runner_plugin_installs(
        self,
        runner_id: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v1/runners/{urllib.parse.quote(runner_id, safe='')}/plugins/installs",
            query={"limit": limit, "cursor": cursor},
        )

    # ---- Runners & Jobs (Automation) ----

    def list_runners(self, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json("GET", "/api/v1/runners", query={"limit": 200, "cursor": cursor})
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def create_runner(
        self,
        *,
        name: str,
        platform: str = "",
        labels: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": name}
        if platform:
            payload["platform"] = platform
        if labels:
            payload["labels"] = dict(labels)
        return self.request_json("POST", "/api/v1/runners", payload=payload)

    def get_runner(self, runner_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/runners/{runner_id}")

    def update_runner(
        self,
        runner_id: str,
        *,
        version: int | None = None,
        name: str | None = None,
        platform: str | None = None,
        labels: Mapping[str, str] | None = None,
        max_concurrency: int | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if platform is not None:
            payload["platform"] = platform
        if labels is not None:
            payload["labels"] = dict(labels)
        if max_concurrency is not None:
            payload["max_concurrency"] = int(max_concurrency)
        if status is not None:
            payload["status"] = status
        if not payload:
            raise UsageError("更新 Runner 至少需要一个字段")
        ver = int(version) if version is not None else int(self.get_runner(runner_id)["version"])
        return self.request_json(
            "PATCH",
            f"/api/v1/runners/{runner_id}",
            payload=payload,
            headers={"If-Match": self._if_match(ver)},
        )

    def restore_runner(self, runner_id: str, *, version: int | None = None) -> dict[str, Any]:
        if version is None:
            version = int(self.get_runner(runner_id)["version"])
        return self.request_json(
            "POST",
            f"/api/v1/runners/{runner_id}/restore",
            payload={},
            headers={"If-Match": self._if_match(version)},
        )

    def purge_runner(self, runner_id: str) -> dict[str, Any]:
        return self.request_json("DELETE", f"/api/v1/runners/{runner_id}/permanent")

    def create_runner_activation(
        self,
        runner_id: str,
        *,
        version: int | None = None,
        expires_in_seconds: int = 900,
    ) -> dict[str, Any]:
        if version is None:
            version = int(self.get_runner(runner_id)["version"])
        return self.request_json(
            "POST",
            f"/api/v1/runners/{runner_id}/activation",
            payload={"expires_in_seconds": int(expires_in_seconds)},
            headers={"If-Match": self._if_match(version)},
        )

    def activate_runner(self, activation_code: str, *, device_id: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/api/v1/runner/activate",
            payload={"activation_code": activation_code, "device_id": device_id},
            auth=False,
        )

    def get_runner_me(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/runner/me")

    def get_runner_config(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/runner/config")

    def report_runner(
        self,
        *,
        client_version: str,
        hostname: str = "",
        os: str = "",
        arch: str = "",
        environment: Mapping[str, Any] | None = None,
        projects: Sequence[Mapping[str, Any]] | None = None,
        plugins: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"client_version": client_version}
        if hostname:
            payload["hostname"] = hostname
        if os:
            payload["os"] = os
        if arch:
            payload["arch"] = arch
        if environment is not None:
            payload["environment"] = dict(environment)
        if projects is not None:
            payload["projects"] = [dict(p) for p in projects]
        if plugins is not None:
            payload["plugins"] = [dict(p) for p in plugins]
        return self.request_json("POST", "/api/v1/runner/report", payload=payload)

    def get_runner_ssh_ca(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/runner/ssh-ca")

    def create_job(
        self,
        repo_id: str,
        *,
        commit_oid: str,
        pipeline_path: str = ".hub/pipeline.json",
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/repositories/{repo_id}/jobs",
            payload={"commit_oid": commit_oid, "pipeline_path": pipeline_path},
        )

    def list_jobs(self, repo_id: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/repositories/{repo_id}/jobs",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/jobs/{job_id}")

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self.request_json("POST", f"/api/v1/jobs/{job_id}/cancel", payload={})

    def get_job_logs(self, job_id: str, *, after: int = 0, limit: int = 200) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v1/jobs/{job_id}/logs",
            query={"after": after, "limit": limit},
        )

    def get_all_job_logs(self, job_id: str, *, after: int = 0, max_pages: int = 50) -> list[dict[str, Any]]:
        logs: list[dict[str, Any]] = []
        cursor_seq = max(0, int(after))
        for _ in range(max_pages):
            page = self.get_job_logs(job_id, after=cursor_seq, limit=200)
            batch = page.get("items") or []
            if not isinstance(batch, list) or not batch:
                break
            logs.extend(x for x in batch if isinstance(x, dict))
            cursor_seq = int(batch[-1]["sequence"])
            if not page.get("next_cursor") and len(batch) < 200:
                break
        return logs

    def list_job_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        res = self.request_json("GET", f"/api/v1/jobs/{job_id}/artifacts")
        items = res.get("items") or []
        return [x for x in items if isinstance(x, dict)]

    def download_artifact_bytes(self, artifact_id: str, *, expected_sha256: str | None = None) -> bytes:
        _, _, raw = self.request_raw(
            "GET",
            f"/api/v1/artifacts/{artifact_id}/content",
            headers={"Accept": "*/*"},
        )
        if expected_sha256:
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != expected_sha256.lower():
                raise ValidationError(
                    f"构建制品 {artifact_id} SHA-256 校验失败: 预期 {expected_sha256}, 实际 {actual}",
                    code="HUB_CHECKSUM_MISMATCH",
                    source="hub",
                )
        return raw

    # ---- Runner Execution Protocol (`/api/v1/runner/*`) ----

    def claim_job(self) -> dict[str, Any] | None:
        status, _, raw = self.request_raw(
            "POST",
            "/api/v1/runner/claim",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        if status == 204 or not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(f"解析 claim 响应失败: {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc
        if not isinstance(parsed, dict):
            raise RuntimeFailure("claim 响应格式非法", code="HUB_BAD_RESPONSE", source="hub")
        return parsed

    def download_attempt_source(self, attempt_id: str) -> bytes:
        _, _, raw = self.request_raw(
            "GET",
            f"/api/v1/runner/attempts/{attempt_id}/source",
            headers={"Accept": "application/x-tar, */*"},
        )
        return raw

    def start_attempt(self, attempt_id: str, *, fencing_token: int) -> None:
        self.request_json(
            "POST",
            f"/api/v1/runner/attempts/{attempt_id}/start",
            payload={},
            headers={"X-Fencing-Token": str(fencing_token)},
        )

    def heartbeat_attempt(self, attempt_id: str, *, fencing_token: int) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/runner/attempts/{attempt_id}/heartbeat",
            payload={},
            headers={"X-Fencing-Token": str(fencing_token)},
        )

    def append_attempt_log(
        self,
        attempt_id: str,
        *,
        fencing_token: int,
        sequence: int,
        stream: str,
        text: str,
    ) -> None:
        payload = {"sequence": int(sequence), "stream": stream, "text": text}
        headers = {"X-Fencing-Token": str(fencing_token)}
        path = f"/api/v1/runner/attempts/{attempt_id}/logs"
        # Long-running steps can outlive a pooled keep-alive connection;
        # retry once on a fresh connection when the stale socket closes.
        for attempt in (0, 1):
            try:
                self.request_json("POST", path, payload=payload, headers=headers)
                return
            except RuntimeFailure as exc:
                if attempt == 0 and exc.code == "HUB_UNREACHABLE" and exc.retryable:
                    continue
                raise

    def upload_attempt_artifact(
        self,
        attempt_id: str,
        *,
        fencing_token: int,
        name: str,
        data: bytes,
    ) -> dict[str, Any]:
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValidationError(
                f"制品 {name} 大小 {len(data)} 字节超过 Hub 100 MiB 上限",
                code="HUB_PAYLOAD_TOO_LARGE",
                source="hub",
            )
        _, _, raw = self.request_raw(
            "POST",
            f"/api/v1/runner/attempts/{attempt_id}/artifacts",
            body=data,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Fencing-Token": str(fencing_token),
                "X-Artifact-Name": name,
            },
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeFailure(f"解析制品上传响应失败: {exc}", code="HUB_BAD_RESPONSE", source="hub") from exc
        if not isinstance(parsed, dict):
            raise RuntimeFailure("制品上传响应格式非法", code="HUB_BAD_RESPONSE", source="hub")
        return parsed

    def finish_attempt(
        self,
        attempt_id: str,
        *,
        fencing_token: int,
        state: str,
        exit_code: int = 0,
        error_code: str = "",
        error_message: str = "",
        result_json: str = "{}",
    ) -> None:
        payload = {
            "state": state,
            "exit_code": int(exit_code),
            "error_code": error_code,
            "error_message": error_message,
            "result_json": result_json,
        }
        headers = {"X-Fencing-Token": str(fencing_token)}
        path = f"/api/v1/runner/attempts/{attempt_id}/result"
        for attempt in (0, 1):
            try:
                self.request_json("POST", path, payload=payload, headers=headers)
                return
            except RuntimeFailure as exc:
                if attempt == 0 and exc.code == "HUB_UNREACHABLE" and exc.retryable:
                    continue
                raise

    # ---- Attachments Pagination (schema 13) ----

    def list_attachments(self, repo_id: str, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/repositories/{repo_id}/attachments",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    # ---- Releases, Environments & Deployments (schema 15) ----

    @staticmethod
    def _if_match(version: int) -> str:
        return f'"v{int(version)}"'

    def create_release(self, repo_id: str, *, build_job_id: str, version_label: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/repositories/{repo_id}/releases",
            payload={"build_job_id": build_job_id, "version_label": version_label},
        )

    def list_releases(self, repo_id: str, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/repositories/{repo_id}/releases",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def get_release(self, release_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/releases/{release_id}")

    def create_environment(
        self,
        project_id: str,
        *,
        slug: str,
        name: str,
        description: str = "",
        target_platform: str = "",
        target_labels: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"slug": slug, "name": name}
        if description:
            payload["description"] = description
        if target_platform:
            payload["target_platform"] = target_platform
        if target_labels:
            payload["target_labels"] = dict(target_labels)
        return self.request_json("POST", f"/api/v1/projects/{project_id}/environments", payload=payload)

    def list_environments(self, project_id: str, *, max_pages: int = 20) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/projects/{project_id}/environments",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def get_environment(self, env_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/environments/{env_id}")

    def get_environment_ssh(self, env_id: str) -> dict[str, Any]:
        """Return the Hub-advertised SSH endpoint for an Environment.

        Contract: ``GET /api/v1/environments/{id}/ssh`` returns
        ``{environment_id, enabled, host, port, username, version, updated_by,
        created_at, updated_at}``.  A 404/``SSH_NOT_CONFIGURED`` means the
        Environment has no SSH deployment surface configured.
        """
        return self.request_json("GET", f"/api/v1/environments/{env_id}/ssh")

    def create_ssh_certificate(
        self,
        env_id: str,
        *,
        public_key: str,
        ttl_seconds: int,
    ) -> dict[str, Any]:
        """Request a short-lived SSH user certificate for an Environment.

        Contract: ``POST /api/v1/environments/{id}/ssh/certificates`` with
        ``{public_key, ttl_seconds}`` returns 201 and
        ``{id, environment_id, serial, key_id, principal,
        public_key_fingerprint, certificate, ca_public_key, host, port,
        username, ttl_seconds, valid_after, valid_before, expires_at,
        created_at}``.
        """
        return self.request_json(
            "POST",
            f"/api/v1/environments/{env_id}/ssh/certificates",
            payload={
                "public_key": public_key,
                "ttl_seconds": int(ttl_seconds),
            },
        )

    def resolve_environment(self, env_ref: str, *, project_ref: str | None = None) -> dict[str, Any]:
        clean = str(env_ref or "").strip()
        if not clean:
            raise UsageError("环境标识不能为空")
        if is_uuid(clean):
            return self.get_environment(clean)
        proj_filter = project_ref
        env_slug = clean
        if "/" in clean:
            proj_filter, env_slug = clean.split("/", 1)
        if proj_filter:
            proj = self.resolve_project(proj_filter)
            envs = self.list_environments(str(proj["id"]))
            matches = [e for e in envs if e.get("slug") == env_slug or e.get("name") == env_slug]
            if not matches:
                raise UsageError(f"工程 {proj.get('slug') or proj['id']} 中未找到环境: {env_slug!r}")
            if len(matches) > 1:
                raise UsageError(f"环境名称 {env_slug!r} 不唯一，请使用 UUID 或 slug")
            return matches[0]
        found: list[dict[str, Any]] = []
        for proj in self.list_projects():
            for e in self.list_environments(str(proj["id"])):
                if e.get("slug") == env_slug or e.get("name") == env_slug:
                    found.append(e)
        if not found:
            raise UsageError(f"未在可访问工程中找到环境: {clean!r}")
        if len(found) > 1:
            ids = ", ".join(f"{e.get('slug')}({e.get('id')})" for e in found[:5])
            raise UsageError(f"环境名称 {clean!r} 命中多个工程 ({ids})，请指定 --project-hub 或 UUID")
        return found[0]

    def update_environment(
        self,
        env_id: str,
        *,
        version: int | None = None,
        name: str | None = None,
        description: str | None = None,
        target_platform: str | None = None,
        target_labels: Mapping[str, str] | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if target_platform is not None:
            payload["target_platform"] = target_platform
        if target_labels is not None:
            payload["target_labels"] = dict(target_labels)
        if state is not None:
            payload["state"] = state
        if not payload:
            raise UsageError("更新环境至少需要提供一个字段（--name/--description/--platform/--label/--state）")
        ver = int(version) if version is not None else int(self.get_environment(env_id)["version"])
        return self.request_json(
            "PATCH",
            f"/api/v1/environments/{env_id}",
            payload=payload,
            headers={"If-Match": self._if_match(ver)},
        )

    def delete_environment(self, env_id: str, *, version: int | None = None) -> dict[str, Any]:
        ver = int(version) if version is not None else int(self.get_environment(env_id)["version"])
        return self.request_json(
            "DELETE",
            f"/api/v1/environments/{env_id}",
            headers={"If-Match": self._if_match(ver)},
        )

    def create_deployment(self, env_id: str, *, release_id: str) -> dict[str, Any]:
        return self.request_json(
            "POST",
            f"/api/v1/environments/{env_id}/deployments",
            payload={"release_id": release_id},
        )

    def list_deployments(self, env_id: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.request_json(
                "GET",
                f"/api/v1/environments/{env_id}/deployments",
                query={"limit": 200, "cursor": cursor},
            )
            batch = page.get("items") or []
            if isinstance(batch, list):
                items.extend(x for x in batch if isinstance(x, dict))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items

    def get_deployment(self, deployment_id: str) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v1/deployments/{deployment_id}")

    def cancel_deployment(self, deployment_id: str, *, version: int | None = None) -> dict[str, Any]:
        ver = int(version) if version is not None else int(self.get_deployment(deployment_id)["version"])
        return self.request_json(
            "POST",
            f"/api/v1/deployments/{deployment_id}/cancel",
            payload={},
            headers={"If-Match": self._if_match(ver)},
        )

    def rollback_deployment(self, deployment_id: str, *, version: int | None = None) -> dict[str, Any]:
        ver = int(version) if version is not None else int(self.get_deployment(deployment_id)["version"])
        return self.request_json(
            "POST",
            f"/api/v1/deployments/{deployment_id}/rollback",
            payload={},
            headers={"If-Match": self._if_match(ver)},
        )

    def reconcile_deployment(
        self,
        deployment_id: str,
        *,
        observed: str,
        release_id: str | None = None,
        version: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"observed": observed}
        if release_id is not None:
            payload["release_id"] = release_id
        ver = int(version) if version is not None else int(self.get_deployment(deployment_id)["version"])
        return self.request_json(
            "POST",
            f"/api/v1/deployments/{deployment_id}/reconcile",
            payload=payload,
            headers={"If-Match": self._if_match(ver)},
        )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def git_blob_sha1(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()
