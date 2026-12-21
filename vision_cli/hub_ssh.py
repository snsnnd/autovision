"""Short-lived SSH key/certificate material for ``hub ssh``.

The Hub server contract is intentionally thin: an Environment advertises its SSH
endpoint via ``GET /api/v1/environments/{id}/ssh`` and issues a short-lived user
certificate via ``POST /api/v1/environments/{id}/ssh/certificates``.  This module
owns the local-only pieces (temp directory, ``ssh-keygen`` bootstrap, native
``ssh`` launch) so the domain handler stays testable and never shells out itself.
"""

from __future__ import annotations

import getpass
import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .errors import CliError, RuntimeFailure, UsageError

TEMP_DIR_PREFIX = "vcli-hub-ssh-"


def _which(name: str) -> str | None:
    """Indirection point for tests and for consistent ``PATH`` lookup."""
    return shutil.which(name)


def _run(argv: Sequence[str], **kwargs: Any) -> Any:
    """Indirection point so tests never launch a real ``ssh-keygen``/``ssh``."""
    return subprocess.run(list(argv), **kwargs)


def _returncode(result: Any) -> int:
    try:
        return int(getattr(result, "returncode", 1))
    except (TypeError, ValueError):
        return 1


def _stderr(result: Any) -> str:
    raw = getattr(result, "stderr", "") or ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return str(raw).strip()


@dataclass(frozen=True)
class SshTarget:
    """Resolved SSH destination plus provenance for the receipt."""

    identifier: str
    environment: dict[str, Any] | None
    host: str
    port: int
    user: str
    resolution: str
    resolution_error: str | None = None
    ssh_config: dict[str, Any] | None = None
    requested_user: str | None = None
    use_certificate: bool = False

    @property
    def environment_id(self) -> str | None:
        if not self.environment:
            return None
        value = str(self.environment.get("id") or "").strip()
        return value or None

    @property
    def config_username(self) -> str | None:
        if not self.ssh_config:
            return None
        return _first_str(self.ssh_config, "username", "user")


def _first_str(mapping: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _configured_port(mapping: dict[str, Any]) -> int | None:
    raw = mapping.get("port")
    if raw is None:
        return None
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _server_code(exc: CliError) -> str | None:
    """Return the raw server error code (without the client ``HUB_`` prefix)."""
    raw = getattr(exc, "code", None)
    if not raw:
        return None
    text = str(raw)
    return text[4:] if text.startswith("HUB_") else text


def _ssh_error_code(exc: CliError, *, grant: bool) -> str | None:
    """Map finalized Hub SSH error codes onto the existing CLI ``HUB_SSH_*``."""
    raw = _server_code(exc)
    if raw in ("SSH_NOT_CONFIGURED", "SSH_CONFIG_DISABLED"):
        return "HUB_SSH_NOT_CONFIGURED"
    if raw in ("SSH_CA_UNAVAILABLE", "SSH_PUBLIC_KEY_INVALID"):
        return "HUB_SSH_GRANT_FAILED"
    if grant:
        return "HUB_SSH_GRANT_FAILED"
    status = exc.details.get("http_status")
    if status in (400, 404, 405, 501):
        return "HUB_SSH_NOT_CONFIGURED"
    return None


def _ssh_error_details(exc: CliError, **extra: Any) -> dict[str, Any]:
    details: dict[str, Any] = {
        "http_status": exc.details.get("http_status"),
        "hub_code": getattr(exc, "code", None),
        "server_code": _server_code(exc),
    }
    details.update(extra)
    return details


def _fallback_user(user: str | None) -> str:
    return (
        str(user).strip()
        if user and str(user).strip()
        else os.environ.get("USER")
        or os.environ.get("USERNAME")
        or getpass.getuser()
    )


def resolve_target(
    client: Any,
    environment_ref: str,
    *,
    user: str | None = None,
    port: int | None = None,
    project_ref: str | None = None,
) -> SshTarget:
    """Resolve an Environment (id/slug) or fall back to treating ``ref`` as host.

    Resolution order mirrors the existing Hub domain: direct
    ``GET /api/v1/environments/{ref}`` first (works for UUIDs and servers that
    expose slug lookup), then the existing project/environment list resolver.
    A not-found result falls back to ``ref`` as the SSH host; the receipt records
    ``resolution=host_fallback`` instead of pretending an Environment exists.
    In that degraded path ``--user``/``--port`` apply and no certificate is
    requested because there is no Environment SSH configuration.

    When an Environment resolves, ``GET /api/v1/environments/{id}/ssh`` must
    report ``enabled=true`` plus ``host``/``username``.  A differing ``--user``
    is rejected with ``SSH_USER_MISMATCH``; the CLI never silently switches the
    account.  The certificate response remains authoritative for the final
    connection fields.
    """
    clean = str(environment_ref or "").strip()
    if not clean:
        raise UsageError("环境标识不能为空")

    requested_user = str(user).strip() if user and str(user).strip() else None
    environment: dict[str, Any] | None = None
    resolution = "environment"
    resolution_error: str | None = None

    direct_failed = False
    try:
        environment = client.get_environment(clean)
    except CliError as exc:
        # UUID/slug direct lookup may be unimplemented (404) or reject a slug
        # path (400/422); in those cases try the existing list-based resolver.
        if exc.details.get("http_status") not in (400, 404, 422):
            raise
        direct_failed = True
    except ValueError:
        # Refs containing path separators/spaces are not valid single path
        # segments; let the existing resolver split project/env instead.
        direct_failed = True

    if direct_failed or environment is None:
        try:
            environment = client.resolve_environment(clean, project_ref=project_ref)
        except CliError as resolve_exc:
            if resolve_exc.returncode != UsageError.returncode:
                raise
            resolution = "host_fallback"
            resolution_error = str(resolve_exc)

    if environment is None:
        return SshTarget(
            identifier=clean,
            environment=None,
            host=clean,
            port=int(port) if port is not None else 22,
            user=_fallback_user(user),
            resolution="host_fallback",
            resolution_error=resolution_error,
            ssh_config=None,
            requested_user=requested_user,
            use_certificate=False,
        )

    identifier = str(environment.get("id") or "").strip()
    if not identifier:
        raise RuntimeFailure(
            f"Hub 环境 {clean!r} 缺少 id，无法获取 SSH 配置",
            code="HUB_SSH_NOT_CONFIGURED",
            source="hub",
            retryable=False,
            details={"environment_ref": clean},
        )

    try:
        ssh_config = client.get_environment_ssh(identifier)
    except CliError as exc:
        mapped = _ssh_error_code(exc, grant=False)
        if mapped is None:
            raise
        raise RuntimeFailure(
            f"Hub 环境 {clean!r} SSH 配置不可用: {exc}",
            code=mapped,
            source="hub",
            retryable=False,
            details=_ssh_error_details(
                exc,
                environment_ref=clean,
                environment_id=identifier,
                ssh_identifier=identifier,
                resolution=resolution,
            ),
        ) from exc

    if not isinstance(ssh_config, dict):
        raise RuntimeFailure(
            "Hub SSH 配置响应格式非法",
            code="HUB_SSH_NOT_CONFIGURED",
            source="hub",
            retryable=False,
            details={"environment_ref": clean, "ssh_identifier": identifier},
        )
    if ssh_config.get("enabled") is False:
        raise RuntimeFailure(
            f"Hub 环境 {clean!r} 的 SSH 配置已禁用",
            code="HUB_SSH_NOT_CONFIGURED",
            source="hub",
            retryable=False,
            details={
                "environment_ref": clean,
                "environment_id": identifier,
                "ssh_identifier": identifier,
                "resolution": resolution,
                "server_code": "SSH_CONFIG_DISABLED",
            },
        )

    host = _first_str(ssh_config, "host", "hostname", "address")
    configured_user = _first_str(ssh_config, "username", "user", "login", "default_user")
    if not host or not configured_user:
        raise RuntimeFailure(
            f"Hub 环境 {clean!r} 的 SSH 配置缺少 host/username",
            code="HUB_SSH_NOT_CONFIGURED",
            source="hub",
            retryable=False,
            details={
                "environment_ref": clean,
                "environment_id": identifier,
                "ssh_identifier": identifier,
                "resolution": resolution,
                "server_code": "SSH_NOT_CONFIGURED",
                "has_host": bool(host),
                "has_username": bool(configured_user),
            },
        )
    if requested_user is not None and requested_user != configured_user:
        raise UsageError(
            f"环境 SSH 用户为 {configured_user!r}，与 --user {requested_user!r} 不一致",
            code="SSH_USER_MISMATCH",
            source="cli",
            details={
                "environment_ref": clean,
                "environment_id": identifier,
                "configured_username": configured_user,
                "requested_user": requested_user,
            },
        )

    configured_port = _configured_port(ssh_config)
    resolved_port = configured_port or (int(port) if port is not None else 22)

    return SshTarget(
        identifier=identifier,
        environment=environment,
        host=host,
        port=resolved_port,
        user=configured_user,
        resolution=resolution,
        resolution_error=resolution_error,
        ssh_config=ssh_config,
        requested_user=requested_user,
        use_certificate=True,
    )


@dataclass(frozen=True)
class PreparedSession:
    temp_dir: Path
    private_key: Path
    certificate: Path | None
    public_key: str
    certificate_response: dict[str, Any] | None
    command: list[str]
    identity_source: str
    host: str
    port: int
    user: str


def make_temp_dir() -> Path:
    """Create a private temporary directory for key/certificate material."""
    path = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX))
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def cleanup_temp_dir(path: Path | None) -> None:
    if path is None:
        return
    shutil.rmtree(path, ignore_errors=True)


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_public_key(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeFailure(
            f"读取 SSH 公钥失败: {path}: {exc}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"public_key_path": str(path)},
        ) from exc
    if not text:
        raise RuntimeFailure(
            f"SSH 公钥为空: {path}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"public_key_path": str(path)},
        )
    return text


def _derive_public_key(private_key: Path) -> str:
    exe = _which("ssh-keygen")
    if not exe:
        raise RuntimeFailure(
            "未找到系统 ssh-keygen，无法从 --identity 私钥导出公钥",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"identity": str(private_key)},
        )
    try:
        result = _run(
            [exe, "-y", "-f", str(private_key)],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise RuntimeFailure(
            f"调用 ssh-keygen 导出公钥失败: {exc}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"identity": str(private_key)},
        ) from exc
    if _returncode(result) != 0:
        raise RuntimeFailure(
            f"ssh-keygen -y 失败（exit={_returncode(result)}）: {_stderr(result)}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"identity": str(private_key), "stderr": _stderr(result)},
        )
    stdout = getattr(result, "stdout", "") or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    text = str(stdout).strip()
    if not text:
        raise RuntimeFailure(
            f"ssh-keygen -y 未返回公钥: {private_key}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"identity": str(private_key)},
        )
    return text


def prepare_identity(temp_dir: Path, identity: str | None) -> tuple[Path, str, str]:
    """Return ``(private_key, public_key_text, identity_source)``.

    Without ``--identity`` a fresh Ed25519 pair is generated in ``temp_dir`` via
    the system OpenSSH ``ssh-keygen``.  With ``--identity`` the caller-provided
    private key is reused; its adjacent ``.pub`` is preferred and otherwise the
    public half is derived with ``ssh-keygen -y``.
    """
    if identity and str(identity).strip():
        private_key = Path(str(identity).strip()).expanduser().resolve()
        if not private_key.is_file():
            raise UsageError(f"--identity 私钥不存在: {private_key}")
        public_path = Path(str(private_key) + ".pub")
        public_key = _read_public_key(public_path) if public_path.is_file() else _derive_public_key(private_key)
        _chmod_private(private_key)
        return private_key, public_key, "provided"

    exe = _which("ssh-keygen")
    if not exe:
        raise RuntimeFailure(
            "未找到系统 ssh-keygen（Windows 请启用 OpenSSH Client），无法生成临时 Ed25519 密钥对",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"required": "ssh-keygen"},
        )
    private_key = temp_dir / "id_ed25519"
    try:
        result = _run(
            [
                exe,
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-f",
                str(private_key),
                "-C",
                "vision-cli-hub-ssh",
            ],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise RuntimeFailure(
            f"调用 ssh-keygen 生成密钥失败: {exc}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"ssh_keygen": exe},
        ) from exc
    if _returncode(result) != 0:
        raise RuntimeFailure(
            f"ssh-keygen 生成密钥失败（exit={_returncode(result)}）: {_stderr(result)}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"ssh_keygen": exe, "stderr": _stderr(result)},
        )
    public_path = Path(str(private_key) + ".pub")
    if not private_key.is_file() or not public_path.is_file():
        raise RuntimeFailure(
            f"ssh-keygen 未生成预期的密钥文件: {private_key}",
            code="SSH_KEYGEN_FAILED",
            source="local",
            retryable=False,
            details={"private_key": str(private_key), "public_key": str(public_path)},
        )
    _chmod_private(private_key)
    return private_key, _read_public_key(public_path), "generated"


def request_certificate(
    client: Any,
    target: SshTarget,
    *,
    public_key: str,
    ttl_seconds: int,
) -> dict[str, Any]:
    try:
        response = client.create_ssh_certificate(
            target.identifier,
            public_key=public_key,
            ttl_seconds=ttl_seconds,
        )
    except CliError as exc:
        mapped = _ssh_error_code(exc, grant=True) or "HUB_SSH_GRANT_FAILED"
        raise RuntimeFailure(
            f"Hub SSH 证书申请失败: {exc}",
            code=mapped,
            source="hub",
            retryable=bool(getattr(exc, "retryable", False)),
            details=_ssh_error_details(
                exc,
                environment_ref=target.identifier,
                environment_id=target.environment_id,
            ),
        ) from exc

    if not isinstance(response, dict):
        raise RuntimeFailure(
            "Hub SSH 证书申请响应格式非法",
            code="HUB_SSH_GRANT_FAILED",
            source="hub",
            retryable=False,
            details={"environment_ref": target.identifier},
        )
    certificate = response.get("certificate")
    if not isinstance(certificate, str) or not certificate.strip():
        raise RuntimeFailure(
            "Hub SSH 证书申请响应缺少 certificate",
            code="HUB_SSH_GRANT_FAILED",
            source="hub",
            retryable=False,
            details={
                "environment_ref": target.identifier,
                "response_keys": sorted(str(k) for k in response),
            },
        )
    return response


def write_certificate(temp_dir: Path, certificate: str) -> Path:
    path = temp_dir / "cert"
    text = certificate.strip() + "\n"
    try:
        path.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise RuntimeFailure(
            f"写入临时 SSH 证书失败: {path}: {exc}",
            code="HUB_SSH_GRANT_FAILED",
            source="local",
            retryable=False,
            details={"certificate_path": str(path)},
        ) from exc
    _chmod_private(path)
    return path


def build_ssh_command(
    private_key: Path,
    certificate: Path | None,
    *,
    port: int,
    user: str,
    host: str,
    known_hosts: Path | None = None,
) -> list[str]:
    clean_user = str(user or "").strip()
    clean_host = str(host or "").strip()
    if not clean_user or not clean_host:
        raise UsageError("SSH 目标 user/host 不能为空")
    if not (1 <= int(port) <= 65535):
        raise UsageError(f"SSH 端口非法: {port!r}")
    argv = ["ssh", "-i", str(private_key)]
    if certificate is not None:
        argv.extend(["-o", f"CertificateFile={certificate}"])
    # Relay sessions bind to an ephemeral 127.0.0.1 port with a fresh host
    # key entry; use an isolated temp known_hosts instead of prompting or
    # polluting the user's ~/.ssh/known_hosts.
    argv.extend(["-o", "StrictHostKeyChecking=accept-new"])
    if known_hosts is not None:
        argv.extend(["-o", f"UserKnownHostsFile={known_hosts}"])
    argv.extend([
        "-o",
        "IdentitiesOnly=yes",
        "-p",
        str(int(port)),
        f"{clean_user}@{clean_host}",
    ])
    return argv


def plan_ssh_command(
    *,
    with_certificate: bool,
    port: int,
    user: str,
    host: str,
) -> list[str]:
    """Return a placeholder command template without touching key/cert files."""
    clean_user = str(user or "").strip()
    clean_host = str(host or "").strip()
    if not clean_user or not clean_host:
        raise UsageError("SSH 目标 user/host 不能为空")
    if not (1 <= int(port) <= 65535):
        raise UsageError(f"SSH 端口非法: {port!r}")
    argv = ["ssh", "-i", "<temp_key>"]
    if with_certificate:
        argv.extend(["-o", "CertificateFile=<temp_cert>"])
    argv.extend([
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=<temp_known_hosts>",
        "-o",
        "IdentitiesOnly=yes",
        "-p",
        str(int(port)),
        f"{clean_user}@{clean_host}",
    ])
    return argv


def prepare_session(
    client: Any,
    target: SshTarget,
    *,
    temp_dir: Path,
    ttl_seconds: int,
    identity: str | None = None,
    connect_host: str | None = None,
    connect_port: int | None = None,
) -> PreparedSession:
    private_key, public_key, identity_source = prepare_identity(temp_dir, identity)
    if not target.use_certificate:
        # No Environment SSH configuration: the degraded host fallback uses
        # normal native ssh authentication (agent/password/--identity).
        command = build_ssh_command(
            private_key,
            None,
            port=target.port,
            user=target.user,
            host=target.host,
            known_hosts=temp_dir / "known_hosts",
        )
        return PreparedSession(
            temp_dir=temp_dir,
            private_key=private_key,
            certificate=None,
            public_key=public_key,
            certificate_response=None,
            command=command,
            identity_source=identity_source,
            host=target.host,
            port=target.port,
            user=target.user,
        )

    response = request_certificate(
        client,
        target,
        public_key=public_key,
        ttl_seconds=int(ttl_seconds),
    )
    certificate = write_certificate(temp_dir, str(response["certificate"]))
    host = connect_host or _first_str(response, "host") or target.host
    configured_port = _configured_port(response)
    port = int(connect_port) if connect_port is not None else (configured_port or target.port)
    user = _first_str(response, "username", "user") or target.user
    command = build_ssh_command(
        private_key,
        certificate,
        port=port,
        user=user,
        host=host,
        known_hosts=temp_dir / "known_hosts",
    )
    return PreparedSession(
        temp_dir=temp_dir,
        private_key=private_key,
        certificate=certificate,
        public_key=public_key,
        certificate_response=response,
        command=command,
        identity_source=identity_source,
        host=host,
        port=port,
        user=user,
    )


def format_command(argv: Sequence[str]) -> str:
    values = [str(v) for v in argv]
    if os.name == "nt":
        return subprocess.list2cmdline(values)
    return shlex.join(values)


def execute_ssh(argv: Sequence[str]) -> int:
    """Run native ``ssh`` with inherited stdio and map failures to one code."""
    if not _which("ssh"):
        raise RuntimeFailure(
            "未找到系统 ssh（Windows 请启用 OpenSSH Client）",
            code="SSH_EXEC_FAILED",
            source="local",
            retryable=False,
            details={"required": "ssh", "ssh_command": [str(v) for v in argv]},
        )
    try:
        result = _run(argv)
    except OSError as exc:
        raise RuntimeFailure(
            f"启动原生 ssh 失败: {exc}",
            code="SSH_EXEC_FAILED",
            source="local",
            retryable=False,
            details={"ssh_command": [str(v) for v in argv]},
        ) from exc
    code = _returncode(result)
    if code != 0:
        raise RuntimeFailure(
            f"SSH 会话异常退出（exit={code}）",
            code="SSH_EXEC_FAILED",
            source="local",
            retryable=False,
            details={"exit_code": code, "ssh_command": [str(v) for v in argv]},
        )
    return code
