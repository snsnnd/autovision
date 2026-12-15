"""Windows OpenSSH bootstrap for field deployment.

This module owns the *local* OpenSSH installation lifecycle used by
``vcli hub ssh`` and the field deployment flow:

* detect ``ssh.exe``/``scp.exe``/``sshd.exe``, Windows capability state,
  the ``sshd`` service, port 22 listeners and the inbound firewall rule;
* build an idempotent, preview-by-default install plan;
* execute that plan only with ``apply=True``, Administrator elevation and an
  injected runner (so unit tests never touch PowerShell or Windows Update).

Security stance
---------------
* Preview is the default.  ``apply=True`` without elevation raises
  :class:`vision_cli.elevate.ElevationRequiredError` and runs nothing.
* The module never writes private keys or passwords.  ``vcli hub ssh`` keeps
  generating a temporary Ed25519 key and requesting a short-lived Hub
  certificate; this module only installs/start OpenSSH itself.
* ``Administrators`` group membership is **read-only by default**
  (:func:`admin_membership`).  :func:`grant_admin_membership` is an explicit,
  audited opt-in that additionally requires the exact confirmation token and
  an interactive TTY.  :func:`installer_profile` is the deployment/installer
  wrapper: it still requires ``grant_admin=True`` plus the exact token and is
  audited, but may run from an elevated installer (explicit install-time
  authorization, not a silent path).  There is no default-on promotion.
* Adding an account to ``Administrators`` does **not** remove UAC prompts for
  future elevated launches.  The no-per-run-UAC solution is an already-elevated
  daemon/service or scheduled task.
* Server installation (``sshd`` + port 22 firewall rule) is never selected by
  default; callers must pass ``components=("client", "server")``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .elevate import ElevationRequiredError, is_admin
from .errors import RuntimeFailure, UsageError

__all__ = [
    "APPLY_TIMEOUT",
    "CLIENT_COMPONENT",
    "DEFAULT_COMPONENTS",
    "DETECT_TIMEOUT",
    "FIREWALL_RULE_NAME",
    "OPENSSH_CLIENT_CAPABILITY",
    "OPENSSH_SERVER_CAPABILITY",
    "POWERSHELL_EXE",
    "SERVER_COMPONENT",
    "SSHD_SERVICE",
    "SSH_PORT",
    "admin_grant_confirmation_token",
    "admin_membership",
    "apply_install",
    "detect",
    "grant_admin_membership",
    "installer_profile",
    "plan_install",
    "require_admin",
    "ssh_bootstrap",
]

SSH_PORT = 22
OPENSSH_CLIENT_CAPABILITY = "OpenSSH.Client~~~~0.0.1.0"
OPENSSH_SERVER_CAPABILITY = "OpenSSH.Server~~~~0.0.1.0"
SSHD_SERVICE = "sshd"
FIREWALL_RULE_NAME = "OpenSSH-Server-In-TCP"
FIREWALL_DISPLAY_NAME = "OpenSSH Server (sshd)"
POWERSHELL_EXE = os.environ.get("VCLI_POWERSHELL", "powershell.exe")

CLIENT_COMPONENT = "client"
SERVER_COMPONENT = "server"
# Safe default: a desktop/client installer must not silently open port 22.
DEFAULT_COMPONENTS: tuple[str, ...] = (CLIENT_COMPONENT,)
ALL_COMPONENTS = (CLIENT_COMPONENT, SERVER_COMPONENT)

DETECT_TIMEOUT = 30.0
APPLY_TIMEOUT = 900.0
GRANT_TIMEOUT = 120.0

_CLIENT_EXES = ("ssh.exe", "scp.exe", "ssh-keygen.exe")
_OPTIONAL_CLIENT_EXES = ("sftp.exe",)
_SERVER_EXES = ("sshd.exe",)

_JSON_BEGIN = "VCLI_SSH_BOOTSTRAP_JSON_BEGIN"
_JSON_END = "VCLI_SSH_BOOTSTRAP_JSON_END"

_DETECT_SCRIPT_TEMPLATE = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$isElevated = $false
try {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
    $isElevated = [bool]$principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
} catch { }
$result = [ordered]@{}
$caps = [ordered]@{}
foreach ($pair in @(@('client', 'OpenSSH.Client~~~~0.0.1.0'), @('server', 'OpenSSH.Server~~~~0.0.1.0'))) {
    $key = $pair[0]
    $name = $pair[1]
    $entry = [ordered]@{ name = $name; state = $null; query_ok = $false; error = $null }
    if (-not $isElevated) {
        # Get-WindowsCapability -Online needs elevation and can take ~30-40s to
        # fail; rely on executable detection in non-elevated previews.
        $entry.error = 'elevation-required'
        $caps[$key] = $entry
        continue
    }
    try {
        $cap = Get-WindowsCapability -Online -Name $name -ErrorAction Stop
        if ($null -ne $cap) {
            $entry.state = [string]$cap.State
            $entry.query_ok = $true
        } else {
            $entry.error = 'capability-not-found'
        }
    } catch {
        $entry.error = $_.Exception.Message
    }
    $caps[$key] = $entry
}
$result.capabilities = $caps

$svc = [ordered]@{ name = 'sshd'; exists = $false; status = $null; start_type = $null; query_ok = $false; error = $null }
try {
    $service = Get-Service -Name 'sshd' -ErrorAction Stop
    if ($null -ne $service) {
        $svc.exists = $true
        $svc.status = [string]$service.Status
        $svc.query_ok = $true
        try { $svc.start_type = [string]$service.StartType } catch { }
        if ($null -eq $svc.start_type) {
            try {
                $cim = Get-CimInstance -ClassName Win32_Service -Filter "Name='sshd'" -ErrorAction Stop
                if ($null -ne $cim) { $svc.start_type = [string]$cim.StartMode }
            } catch { }
        }
    }
} catch {
    $svc.error = $_.Exception.Message
}
$result.service = $svc

$port = [ordered]@{ port = __PORT__; listening = $false; count = 0; query_ok = $false; error = $null }
try {
    if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
        $port.query_ok = $true
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort __PORT__ -ErrorAction SilentlyContinue)
        $port.count = $listeners.Count
        $port.listening = ($listeners.Count -gt 0)
    } else {
        $port.error = 'NetTCPIP-module-unavailable'
    }
} catch {
    $port.error = $_.Exception.Message
}
$result.port = $port

$firewall = [ordered]@{ rule_name = 'OpenSSH-Server-In-TCP'; exists = $false; enabled = $null; direction = $null; action = $null; local_port = $null; query_ok = $false; error = $null }
try {
    if (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue) {
        $rule = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Select-Object -First 1
        $firewall.query_ok = $true
        if ($null -ne $rule) {
            $firewall.exists = $true
            $firewall.enabled = [string]$rule.Enabled
            $firewall.direction = [string]$rule.Direction
            $firewall.action = [string]$rule.Action
            try {
                $portFilter = $rule | Get-NetFirewallPortFilter
                if ($null -ne $portFilter) { $firewall.local_port = [string]$portFilter.LocalPort }
            } catch { }
        }
    } else {
        $firewall.error = 'NetSecurity-module-unavailable'
    }
} catch {
    $firewall.error = $_.Exception.Message
}
$result.firewall = $firewall

Write-Output 'VCLI_SSH_BOOTSTRAP_JSON_BEGIN'
$result | ConvertTo-Json -Depth 8 -Compress
Write-Output 'VCLI_SSH_BOOTSTRAP_JSON_END'
""".strip()

_ADMIN_MEMBERSHIP_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$result = [ordered]@{}
$result.group = 'Administrators'
$result.query_ok = $false
$result.error = $null
$result.members = @()
$result.in_administrators = $null
$result.elevated_token = $false
$result.user = $null
$result.user_sid = $null
try {
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $result.user = [string]$current.Name
    $result.user_sid = [string]$current.User.Value
    $principal = New-Object System.Security.Principal.WindowsPrincipal($current)
    $result.elevated_token = [bool]$principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
} catch {
    $result.error = $_.Exception.Message
}
try {
    $group = Get-LocalGroup -SID 'S-1-5-32-544' -ErrorAction Stop
    $members = @(Get-LocalGroupMember -Group $group -ErrorAction Stop)
    $names = @()
    $inGroup = $false
    foreach ($member in $members) {
        $sid = [string]$member.SID.Value
        $name = [string]$member.Name
        if ($name) { $names += $name }
        if ($sid -and $result.user_sid -and ($sid -eq $result.user_sid)) { $inGroup = $true }
    }
    $result.members = $names
    $result.in_administrators = [bool]$inGroup
    $result.query_ok = $true
} catch {
    if (-not $result.error) { $result.error = $_.Exception.Message }
}
Write-Output 'VCLI_SSH_BOOTSTRAP_ADMIN_JSON_BEGIN'
$result | ConvertTo-Json -Depth 6 -Compress
Write-Output 'VCLI_SSH_BOOTSTRAP_ADMIN_JSON_END'
""".strip()

_ADMIN_JSON_BEGIN = "VCLI_SSH_BOOTSTRAP_ADMIN_JSON_BEGIN"
_ADMIN_JSON_END = "VCLI_SSH_BOOTSTRAP_ADMIN_JSON_END"


Runner = Callable[..., Any]


# ---------------------------------------------------------------------------
# subprocess / PowerShell helpers
# ---------------------------------------------------------------------------
def _run(argv: Sequence[str], *, timeout: float | None = None, **kwargs: Any) -> Any:
    """Default runner.  Tests inject their own callable instead.

    Output is captured as bytes and decoded as UTF-8 by ``_stdout``/``_stderr``;
    the bundled PowerShell snippets set ``Console.OutputEncoding`` to UTF-8 so
    non-ASCII Windows error messages do not depend on the active code page.
    """
    merged = {"capture_output": True}
    merged.update(kwargs)
    return subprocess.run(list(argv), timeout=timeout, **merged)


def _which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


def _returncode(result: Any) -> int:
    try:
        return int(getattr(result, "returncode", 1))
    except (TypeError, ValueError):
        return 1


def _stdout(result: Any) -> str:
    raw = getattr(result, "stdout", "") or ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _stderr(result: Any) -> str:
    raw = getattr(result, "stderr", "") or ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _tail(text: str, limit: int = 2000) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[-limit:]


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _ps_argv(script: str) -> list[str]:
    return [
        POWERSHELL_EXE,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]


def _format_command(argv: Sequence[str]) -> str:
    return subprocess.list2cmdline([str(token) for token in argv])


def _extract_json(text: str, begin: str, end: str) -> dict[str, Any] | None:
    clean = (text or "").lstrip("\ufeff")
    if begin in clean and end in clean:
        clean = clean.split(begin, 1)[1].split(end, 1)[0]
    else:
        start = clean.find("{")
        stop = clean.rfind("}")
        if start < 0 or stop < start:
            return None
        clean = clean[start : stop + 1]
    try:
        parsed = json.loads(clean)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _validate_port(port: int) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError):
        raise UsageError(f"SSH 端口非法: {port!r}") from None
    if not (1 <= value <= 65535):
        raise UsageError(f"SSH 端口非法: {port!r}")
    return value


def _normalize_components(components: Iterable[str] | str) -> tuple[str, ...]:
    if isinstance(components, str):
        components = (components,)
    values: list[str] = []
    for item in components or ():
        token = str(item).strip().lower()
        if token == "both":
            candidates: tuple[str, ...] = ALL_COMPONENTS
        elif token in ALL_COMPONENTS:
            candidates = (token,)
        else:
            raise UsageError(
                f"未知的 SSH bootstrap 组件: {item!r}（可选 client/server/both）",
                details={"allowed": [*ALL_COMPONENTS, "both"]},
            )
        for candidate in candidates:
            if candidate not in values:
                values.append(candidate)
    if not values:
        raise UsageError("SSH bootstrap 至少需要选择一个组件（client/server/both）")
    return tuple(values)


def require_admin(*, admin: bool | None = None) -> dict[str, Any]:
    """Raise :class:`ElevationRequiredError` unless the process is elevated."""
    elevated = bool(is_admin()) if admin is None else bool(admin)
    if not elevated:
        raise ElevationRequiredError(
            "SSH bootstrap 的 apply 需要 Windows 管理员权限；请先通过 UAC 提升，"
            "或改由已提升的 vcli daemon/service 账户执行。",
            details={
                "operation": "ssh_bootstrap",
                "required": "administrator",
                "preview_hint": "不加 --apply 可先查看计划",
            },
        )
    return {
        "elevated": True,
        "source": "provided" if admin is not None else "process",
    }


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------
def _system32_openssh_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return Path(root) / "System32" / "OpenSSH"


def _locate_exe(
    name: str,
    *,
    which: Callable[[str], str | None],
    system32_dir: str | Path | None = None,
) -> dict[str, Any]:
    candidate = _system32_openssh_dir(system32_dir) / name
    try:
        if candidate.is_file():
            return {"name": name, "present": True, "path": str(candidate), "source": "system32"}
    except OSError:
        pass
    try:
        found = which(name)
    except Exception:  # pragma: no cover - defensive for custom probes
        found = None
    if found:
        return {"name": name, "present": True, "path": str(found), "source": "path"}
    return {"name": name, "present": False, "path": None, "source": None}


def _capability(raw: Mapping[str, Any], key: str, default_name: str) -> dict[str, Any]:
    entry = (raw.get("capabilities") or {}).get(key) or {}
    state = entry.get("state")
    state = str(state) if state is not None else None
    return {
        "name": str(entry.get("name") or default_name),
        "state": state,
        "installed": state == "Installed",
        "query_ok": bool(entry.get("query_ok")),
        "error": entry.get("error"),
    }


def _service(raw: Mapping[str, Any]) -> dict[str, Any]:
    entry = raw.get("service") or {}
    status = entry.get("status")
    status = str(status) if status is not None else None
    start_type = entry.get("start_type")
    start_type = str(start_type) if start_type is not None else None
    return {
        "name": str(entry.get("name") or SSHD_SERVICE),
        "exists": bool(entry.get("exists")),
        "status": status,
        "start_type": start_type,
        "running": status == "Running",
        "automatic": (start_type or "").lower() == "automatic",
        "query_ok": bool(entry.get("query_ok")),
        "error": entry.get("error"),
    }


def _port(raw: Mapping[str, Any], port: int) -> dict[str, Any]:
    entry = raw.get("port") or {}
    count = entry.get("count")
    try:
        count = int(count) if count is not None else 0
    except (TypeError, ValueError):
        count = 0
    return {
        "port": int(entry.get("port") or port),
        "listening": bool(entry.get("listening")),
        "count": count,
        "query_ok": bool(entry.get("query_ok")),
        "error": entry.get("error"),
    }


def _firewall(raw: Mapping[str, Any]) -> dict[str, Any]:
    entry = raw.get("firewall") or {}
    return {
        "rule_name": str(entry.get("rule_name") or FIREWALL_RULE_NAME),
        "exists": bool(entry.get("exists")),
        "enabled": entry.get("enabled"),
        "direction": entry.get("direction"),
        "action": entry.get("action"),
        "local_port": entry.get("local_port"),
        "query_ok": bool(entry.get("query_ok")),
        "error": entry.get("error"),
    }


def detect(
    *,
    runner: Runner | None = None,
    which: Callable[[str], str | None] | None = None,
    system32_dir: str | Path | None = None,
    port: int = SSH_PORT,
    timeout: float = DETECT_TIMEOUT,
) -> dict[str, Any]:
    """Return a structured, side-effect-free OpenSSH snapshot.

    All Windows probes go through ``runner`` so tests can supply a fake.  A
    probe failure is reported in ``probe.error`` instead of raising, so callers
    can still render a conservative plan.
    """
    port = _validate_port(port)
    if os.name != "nt":
        return {
            "supported": False,
            "platform": os.name,
            "ok": False,
            "elevated": False,
            "executables": {},
            "capabilities": {},
            "service": {},
            "port": {},
            "firewall": {},
            "client_ready": False,
            "client_installed": False,
            "server_installed": False,
            "server_ready": False,
            "warnings": ["仅 Windows 支持 OpenSSH bootstrap 检测"],
            "probe": {"ok": False, "error": "unsupported-platform"},
        }

    probe = runner or _run
    which_fn = which or _which
    executables: dict[str, dict[str, Any]] = {}
    for name in (*_CLIENT_EXES, *_OPTIONAL_CLIENT_EXES, *_SERVER_EXES):
        executables[name[:-4]] = _locate_exe(name, which=which_fn, system32_dir=system32_dir)

    script = _DETECT_SCRIPT_TEMPLATE.replace("__PORT__", str(port))
    command = _ps_argv(script)
    raw: dict[str, Any] = {}
    probe_info: dict[str, Any] = {"ok": False, "command": _format_command(command)}
    try:
        result = probe(command, timeout=timeout)
        code = _returncode(result)
        stdout = _stdout(result)
        stderr = _stderr(result)
        parsed = _extract_json(stdout, _JSON_BEGIN, _JSON_END)
        if parsed is None:
            probe_info.update(
                ok=False,
                returncode=code,
                error=_tail(stderr) or "PowerShell 探测未返回可解析 JSON",
            )
        else:
            raw = parsed
            probe_info.update(ok=code == 0, returncode=code)
            if code != 0:
                probe_info["error"] = _tail(stderr) or f"PowerShell 探测退出码 {code}"
    except (OSError, subprocess.SubprocessError) as exc:
        probe_info.update(ok=False, error=f"无法运行 PowerShell 探测: {exc}")

    capabilities = {
        CLIENT_COMPONENT: _capability(raw, CLIENT_COMPONENT, OPENSSH_CLIENT_CAPABILITY),
        SERVER_COMPONENT: _capability(raw, SERVER_COMPONENT, OPENSSH_SERVER_CAPABILITY),
    }
    service = _service(raw)
    port_info = _port(raw, port)
    firewall = _firewall(raw)

    client_present = all(executables[name[:-4]]["present"] for name in _CLIENT_EXES)
    client_system32 = all(
        executables[name[:-4]]["source"] == "system32" for name in _CLIENT_EXES
    )
    client_installed = bool(capabilities[CLIENT_COMPONENT]["installed"] or (client_present and client_system32))
    client_ready = bool(client_present)
    server_installed = bool(
        (capabilities[SERVER_COMPONENT]["installed"] or executables["sshd"]["present"])
        and service["exists"]
    )
    server_ready = bool(executables["sshd"]["present"] and service["exists"] and service["running"])

    elevated = bool(is_admin())
    warnings: list[str] = []
    if not probe_info.get("ok"):
        warnings.append(
            "无法查询 Windows OpenSSH 状态"
            + (f": {probe_info.get('error')}" if probe_info.get("error") else "")
        )
    if not elevated:
        warnings.append("当前进程未提升；apply 需要显式 UAC 管理员授权")
    if not capabilities[CLIENT_COMPONENT]["query_ok"] and not capabilities[SERVER_COMPONENT]["query_ok"]:
        warnings.append(
            "Get-WindowsCapability 不可用（可能需要管理员权限、组策略或 Windows Update 限制）"
        )
    if port_info["listening"] and not service["running"]:
        warnings.append(f"端口 {port} 正在监听，但 sshd 服务未运行；可能存在端口冲突")
    if firewall["query_ok"] and not firewall["exists"]:
        warnings.append(
            f"未发现 {FIREWALL_RULE_NAME} 入站规则；服务端安装后远程客户端可能无法连接"
        )

    return {
        "supported": True,
        "platform": "windows",
        "ok": bool(probe_info.get("ok")),
        "elevated": elevated,
        "executables": executables,
        "capabilities": capabilities,
        "service": service,
        "port": port_info,
        "firewall": firewall,
        "client_ready": client_ready,
        "client_installed": client_installed,
        "server_installed": server_installed,
        "server_ready": server_ready,
        "warnings": warnings,
        "probe": probe_info,
    }


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------
def _action(
    action_id: str,
    *,
    kind: str,
    component: str,
    needed: bool,
    reason: str,
    script: str,
) -> dict[str, Any]:
    command = _ps_argv(script)
    return {
        "id": action_id,
        "kind": kind,
        "component": component,
        "needed": bool(needed),
        "skip": not needed,
        "reason": reason,
        "command": command,
        "command_text": _format_command(command),
    }


def _install_client_script() -> str:
    return (
        f"Add-WindowsCapability -Online -Name '{OPENSSH_CLIENT_CAPABILITY}' "
        "-ErrorAction Stop | Out-Null"
    )


def _install_server_script() -> str:
    return (
        f"Add-WindowsCapability -Online -Name '{OPENSSH_SERVER_CAPABILITY}' "
        "-ErrorAction Stop | Out-Null"
    )


def _set_service_startup_script() -> str:
    return (
        "Set-Service -Name 'sshd' -StartupType Automatic -ErrorAction Stop"
    )


def _start_service_script() -> str:
    return (
        "$svc = Get-Service -Name 'sshd' -ErrorAction Stop; "
        "if ($svc.Status -ne 'Running') { Start-Service -Name 'sshd' -ErrorAction Stop }"
    )


def _firewall_script(port: int) -> str:
    return (
        "if (-not (Get-Command New-NetFirewallRule -ErrorAction SilentlyContinue)) { "
        "throw 'NetSecurity module unavailable' }; "
        f"$rule = Get-NetFirewallRule -Name '{FIREWALL_RULE_NAME}' -ErrorAction SilentlyContinue; "
        "if ($null -eq $rule) { "
        f"New-NetFirewallRule -Name '{FIREWALL_RULE_NAME}' "
        f"-DisplayName '{FIREWALL_DISPLAY_NAME}' -Enabled True -Direction Inbound "
        f"-Protocol TCP -Action Allow -LocalPort {port} -ErrorAction Stop | Out-Null "
        "}"
    )


def _build_actions(
    detected: Mapping[str, Any],
    components: Sequence[str],
    *,
    force: bool,
    port: int,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    if CLIENT_COMPONENT in components:
        installed = bool(detected.get("client_installed"))
        ready = bool(detected.get("client_ready"))
        needed = bool(force or not (installed or ready))
        if installed:
            reason = "OpenSSH.Client 已安装，跳过"
        elif ready:
            reason = "已检测到可用的 ssh/scp/ssh-keygen，跳过系统组件安装（force=True 可强制安装）"
        else:
            reason = "未检测到 OpenSSH.Client，需要安装 ssh/scp/ssh-keygen"
        actions.append(
            _action(
                "install_client",
                kind="windows_capability",
                component=CLIENT_COMPONENT,
                needed=needed,
                reason=reason,
                script=_install_client_script(),
            )
        )

    if SERVER_COMPONENT in components:
        server_installed = bool(detected.get("server_installed"))
        install_server_needed = bool(force or not server_installed)
        actions.append(
            _action(
                "install_server",
                kind="windows_capability",
                component=SERVER_COMPONENT,
                needed=install_server_needed,
                reason=(
                    "未检测到完整 OpenSSH.Server/sshd 服务，需要安装"
                    if install_server_needed
                    else "OpenSSH.Server 与 sshd 服务已存在，跳过"
                ),
                script=_install_server_script(),
            )
        )

        service = detected.get("service") or {}
        service_exists = bool(service.get("exists"))
        set_startup_needed = bool(force or install_server_needed or not service_exists or not service.get("automatic"))
        actions.append(
            _action(
                "set_service_startup",
                kind="service",
                component=SERVER_COMPONENT,
                needed=set_startup_needed,
                reason=(
                    "sshd 启动类型不是 Automatic（或服务尚未安装），需要设置"
                    if set_startup_needed
                    else "sshd 启动类型已是 Automatic，跳过"
                ),
                script=_set_service_startup_script(),
            )
        )

        start_needed = bool(force or install_server_needed or not service_exists or not service.get("running"))
        actions.append(
            _action(
                "start_service",
                kind="service",
                component=SERVER_COMPONENT,
                needed=start_needed,
                reason=(
                    "sshd 服务未运行（或尚未安装），需要启动"
                    if start_needed
                    else "sshd 服务已在运行，跳过"
                ),
                script=_start_service_script(),
            )
        )

        firewall = detected.get("firewall") or {}
        firewall_needed = bool(force or install_server_needed or not firewall.get("exists"))
        actions.append(
            _action(
                "firewall_rule",
                kind="firewall",
                component=SERVER_COMPONENT,
                needed=firewall_needed,
                reason=(
                    f"未发现 TCP {port} 入站规则，需要创建"
                    if firewall_needed
                    else f"已存在 {FIREWALL_RULE_NAME} 入站规则，跳过"
                ),
                script=_firewall_script(port),
            )
        )
    return actions


def plan_install(
    *,
    apply: bool = False,
    components: Iterable[str] | str = DEFAULT_COMPONENTS,
    force: bool = False,
    port: int = SSH_PORT,
    runner: Runner | None = None,
    detection: Mapping[str, Any] | None = None,
    verify: bool = True,
    include_admin_membership: bool = False,
) -> dict[str, Any]:
    """Build (and with ``apply=True`` execute) an idempotent OpenSSH plan.

    Preview is the default and never runs a mutating command.  ``apply=True``
    requires Administrator elevation only when at least one action is pending;
    an already-installed host is a no-op and does not prompt for UAC.

    ``components`` defaults to ``("client",)``.  Pass
    ``components=("client", "server")`` (or ``"both"``) to install ``sshd``
    and create the port-22 firewall rule.  ``detection`` lets tests bypass
    PowerShell probes.
    """
    port = _validate_port(port)
    comps = _normalize_components(components)
    detected = dict(detection) if detection is not None else detect(runner=runner, port=port)
    actions = _build_actions(detected, comps, force=bool(force), port=port)
    pending = [action for action in actions if not action["skip"]]

    membership: dict[str, Any] | None = None
    if include_admin_membership:
        membership = admin_membership(runner=runner)

    plan: dict[str, Any] = {
        "operation": "remote.ssh-bootstrap",
        "kind": "ssh_bootstrap_plan",
        "platform": detected.get("platform"),
        "supported": bool(detected.get("supported")),
        "ok": bool(detected.get("ok")),
        "apply": bool(apply),
        "preview": not bool(apply),
        "idempotent": True,
        "force": bool(force),
        "components": list(comps),
        "port": port,
        "requires_admin": bool(pending),
        "elevated": bool(detected.get("elevated")),
        "detected": _detected_summary(detected),
        "actions": actions,
        "commands": [action["command"] for action in pending],
        "command_texts": [action["command_text"] for action in pending],
        "skipped": [action["id"] for action in actions if action["skip"]],
        "warnings": list(detected.get("warnings") or []),
        "admin_membership": membership,
        "admin_membership_policy": "read_only_by_default",
        "admin_grant_requires_explicit_opt_in": True,
        "changes_admin_membership": False,
        "note": (
            "预览：未执行任何命令。apply=True 且管理员时才执行 commands。"
            "本模块不会修改 Administrators 组，也不会写入私钥/密码。"
        ),
    }

    if not apply:
        return plan

    if not detected.get("supported"):
        raise RuntimeFailure(
            "OpenSSH bootstrap 仅支持 Windows",
            code="SSH_BOOTSTRAP_UNSUPPORTED_PLATFORM",
            source="local",
            retryable=False,
            details={"platform": detected.get("platform")},
        )

    if not pending:
        plan.update(
            {
                "apply": True,
                "preview": False,
                "applied": True,
                "changed": False,
                "executed": [],
                "verification": dict(detected) if verify else None,
                "note": "幂等：没有待执行动作，未触发 UAC。",
            }
        )
        return plan

    elevation = require_admin()
    executed: list[dict[str, Any]] = []
    for action in pending:
        try:
            result = (runner or _run)(action["command"], timeout=APPLY_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeFailure(
                f"SSH bootstrap 执行失败: {action['id']}: {exc}",
                code="SSH_BOOTSTRAP_APPLY_FAILED",
                source="local",
                retryable=False,
                partial=bool(executed),
                details={
                    "action": action["id"],
                    "command": action["command_text"],
                    "executed": [item["id"] for item in executed],
                },
            ) from exc
        code = _returncode(result)
        entry = {
            "id": action["id"],
            "kind": action["kind"],
            "command": action["command_text"],
            "exit_code": code,
        }
        if code != 0:
            entry["stdout_tail"] = _tail(_stdout(result))
            entry["stderr_tail"] = _tail(_stderr(result))
            executed.append(entry)
            raise RuntimeFailure(
                f"SSH bootstrap 执行失败: {action['id']} (exit={code})",
                code="SSH_BOOTSTRAP_APPLY_FAILED",
                source="local",
                retryable=False,
                partial=True,
                details={
                    "action": action["id"],
                    "exit_code": code,
                    "stderr_tail": entry["stderr_tail"],
                    "stdout_tail": entry["stdout_tail"],
                    "executed": [item["id"] for item in executed],
                },
            )
        executed.append(entry)

    verification = detect(runner=runner, port=port) if verify else None
    plan.update(
        {
            "apply": True,
            "preview": False,
            "applied": True,
            "changed": bool(executed),
            "executed": executed,
            "elevation": elevation,
            "verification": verification,
            "note": (
                f"已执行 {len(executed)} 个动作。未修改 Administrators 组，"
                "未写入私钥/密码。"
            ),
        }
    )
    return plan


def _detected_summary(detected: Mapping[str, Any]) -> dict[str, Any]:
    """Trim the detection snapshot to the fields relevant to a plan receipt."""
    keys = (
        "supported",
        "platform",
        "ok",
        "elevated",
        "client_ready",
        "client_installed",
        "server_installed",
        "server_ready",
        "capabilities",
        "service",
        "port",
        "firewall",
        "executables",
        "warnings",
        "probe",
    )
    return {key: detected.get(key) for key in keys if key in detected}


def apply_install(**kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper for ``plan_install(apply=True, ...)``."""
    kwargs["apply"] = True
    return plan_install(**kwargs)


def installer_profile(
    *,
    apply: bool = False,
    components: Iterable[str] | str = DEFAULT_COMPONENTS,
    force: bool = False,
    port: int = SSH_PORT,
    runner: Runner | None = None,
    detection: Mapping[str, Any] | None = None,
    verify: bool = True,
    grant_admin: bool = False,
    confirm_token: str | None = None,
    audit_log: str | Path | None = None,
    admin_user: str | None = None,
) -> dict[str, Any]:
    """Deployment/installer profile: OpenSSH plan plus an optional admin grant.

    Safety contract:

    * Preview remains the default and never mutates.
    * ``grant_admin=False`` (default) never touches ``Administrators``.
    * ``grant_admin=True`` requires an explicit ``admin_user`` and the exact
      :func:`admin_grant_confirmation_token` value.  A missing/wrong token is
      refused before any install work begins.
    * The grant is executed only with ``apply=True`` and elevation; the
      preview reports ``would_grant`` without changing group membership.
    * OpenSSH actions run before the optional grant; a later grant failure does
      not roll back already-applied OpenSSH changes.
    * Adding an account to ``Administrators`` does **not** remove UAC prompts
      for future elevated launches.  The recommended unattended path is an
      already-elevated daemon/service or scheduled task.

    Returns the normal :func:`plan_install` receipt with an additional
    ``admin_membership`` audit block and ``ssh_changed`` / ``admin_changed``
    split fields.
    """
    grant_target: str | None = None
    if grant_admin:
        if not admin_user or not str(admin_user).strip():
            raise UsageError(
                "grant_admin=True 需要显式 admin_user（要加入 Administrators 的账户）",
                code="SSH_BOOTSTRAP_ADMIN_GRANT_USER_REQUIRED",
                source="cli",
                details={"changed": False},
            )
        grant_target = _validate_admin_user(admin_user)
        expected = admin_grant_confirmation_token(grant_target)
        if str(confirm_token or "") != expected:
            raise UsageError(
                "确认令牌缺失或不匹配；请显式传入 admin_grant_confirmation_token(admin_user) 生成的令牌",
                code="SSH_BOOTSTRAP_ADMIN_GRANT_CONFIRMATION_REQUIRED",
                source="cli",
                details={"changed": False, "target_user": grant_target},
            )

    plan = plan_install(
        apply=apply,
        components=components,
        force=force,
        port=port,
        runner=runner,
        detection=detection,
        verify=verify,
    )
    ssh_changed = bool(plan.get("changed"))

    if not grant_admin:
        admin_block: dict[str, Any] = {
            "requested": False,
            "granted": False,
            "changed": False,
            "preview": not apply,
            "target_user": None,
            "audit_log": None,
            "already_member": None,
            "reason": "not-requested",
            "changes_admin_membership": False,
            "note": (
                "默认不修改 Administrators。无人值守安装推荐使用已提升的 "
                "daemon/service/计划任务，而不是加入管理员组。"
            ),
        }
    elif not apply:
        admin_block = {
            "requested": True,
            "granted": False,
            "changed": False,
            "preview": True,
            "would_grant": True,
            "target_user": grant_target,
            "confirm_token_verified": True,
            "audit_log": str(_resolve_audit_log(audit_log)),
            "already_member": None,
            "reason": "preview",
            "changes_admin_membership": False,
            "note": (
                "预览：未修改 Administrators。apply=True 才会调用审计授权；"
                "加入 Administrators 不会消除未来提权的 UAC 提示。"
            ),
        }
    else:
        grant_result = grant_admin_membership(
            str(grant_target),
            grant_admin=True,
            confirm_token=confirm_token,
            interactive=True,
            runner=runner,
            audit_log=audit_log,
        )
        granted = bool(grant_result.get("changed"))
        admin_block = {
            "requested": True,
            "granted": granted,
            "changed": granted,
            "preview": False,
            "target_user": grant_target,
            "group": grant_result.get("group", "Administrators"),
            "audit_log": grant_result.get("audit_log"),
            "already_member": bool(grant_result.get("already_member")),
            "outcome": grant_result.get("outcome"),
            "command": grant_result.get("command"),
            "command_text": grant_result.get("command_text"),
            "reason": "granted" if granted else "already-member",
            "changes_admin_membership": granted,
            "note": (
                "已按显式请求执行审计授权。加入 Administrators 不会消除未来提权的 "
                "UAC 提示；推荐改用已提升 daemon/service。"
            ),
        }
        if grant_result.get("audit_error"):
            admin_block["audit_error"] = grant_result["audit_error"]

    admin_changed = bool(admin_block.get("granted"))
    plan["installer_profile"] = True
    plan["admin_membership"] = admin_block
    plan["changes_admin_membership"] = admin_changed
    plan["ssh_changed"] = ssh_changed
    plan["admin_changed"] = admin_changed
    plan["changed"] = bool(ssh_changed or admin_changed)
    # The grant helper always checks elevation before its membership read, so
    # grant_admin implies an elevation requirement even for an already-member
    # no-op.
    plan["requires_admin"] = bool(plan.get("requires_admin") or grant_admin)
    plan["uac_note"] = (
        "把账户加入 Administrators 不会移除提权时的 UAC 提示；真正的免 UAC 方案是"
        "已提升的 daemon/service/计划任务，或安装时只提升一次。"
    )
    return plan


def ssh_bootstrap(*, apply: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Public entry point used by a future ``remote ssh-bootstrap`` command."""
    return plan_install(apply=apply, **kwargs)


# ---------------------------------------------------------------------------
# Administrators group: read-only detection + explicit audited grant
# ---------------------------------------------------------------------------
def _normalize_membership(raw: Mapping[str, Any]) -> dict[str, Any]:
    members = raw.get("members")
    if isinstance(members, str):
        members = [members]
    clean_members = sorted({str(item) for item in (members or []) if str(item)})
    in_admin = raw.get("in_administrators")
    return {
        "platform": "windows",
        "available": True,
        "query_ok": bool(raw.get("query_ok")),
        "error": raw.get("error"),
        "user": raw.get("user"),
        "user_sid": raw.get("user_sid"),
        "group": str(raw.get("group") or "Administrators"),
        "in_administrators": bool(in_admin) if in_admin is not None else None,
        "elevated_token": bool(raw.get("elevated_token")),
        "member_count": len(clean_members),
        "members": clean_members,
        "changes_made": False,
    }


def admin_membership(
    *,
    runner: Runner | None = None,
    timeout: float = DETECT_TIMEOUT,
) -> dict[str, Any]:
    """Read-only snapshot of the local ``Administrators`` group.

    Never mutates group membership.  Used by the bootstrap receipt and by
    :func:`grant_admin_membership`; the latter refuses to proceed when this
    probe cannot confirm the current membership.
    """
    if os.name != "nt":
        return {
            "platform": os.name,
            "available": False,
            "query_ok": False,
            "error": "仅 Windows 支持本地 Administrators 组成员查询",
            "user": None,
            "user_sid": None,
            "group": "Administrators",
            "in_administrators": None,
            "elevated_token": False,
            "member_count": None,
            "members": [],
            "changes_made": False,
        }

    command = _ps_argv(_ADMIN_MEMBERSHIP_SCRIPT)
    try:
        result = (runner or _run)(command, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "platform": "windows",
            "available": True,
            "query_ok": False,
            "error": f"无法运行 PowerShell: {exc}",
            "user": None,
            "user_sid": None,
            "group": "Administrators",
            "in_administrators": None,
            "elevated_token": bool(is_admin()),
            "member_count": None,
            "members": [],
            "changes_made": False,
        }

    parsed = _extract_json(_stdout(result), _ADMIN_JSON_BEGIN, _ADMIN_JSON_END)
    if parsed is None:
        return {
            "platform": "windows",
            "available": True,
            "query_ok": False,
            "error": _tail(_stderr(result)) or "Administrators 查询未返回可解析 JSON",
            "user": None,
            "user_sid": None,
            "group": "Administrators",
            "in_administrators": None,
            "elevated_token": bool(is_admin()),
            "member_count": None,
            "members": [],
            "changes_made": False,
        }
    return _normalize_membership(parsed)


def admin_grant_confirmation_token(user: str) -> str:
    """Return the exact token a caller must pass to grant Administrators."""
    return f"GRANT-ADMIN:{str(user).strip()}"


def _validate_admin_user(user: str) -> str:
    clean = str(user or "").strip()
    if not clean:
        raise UsageError("grant_admin_membership 需要非空用户名")
    if len(clean) > 256:
        raise UsageError("用户名过长")
    if clean.startswith("-"):
        raise UsageError("用户名不能以 '-' 开头")
    forbidden = {"'", '"', "`", ";", "$", "|", "&", "<", ">"}
    if any(char in forbidden or ord(char) < 32 for char in clean):
        raise UsageError(
            "用户名包含不安全字符（引号/控制符/命令分隔符），拒绝用于 Add-LocalGroupMember"
        )
    return clean


def _stdin_is_interactive() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:  # pragma: no cover - defensive
        return False


def _resolve_audit_log(audit_log: str | Path | None) -> Path:
    if audit_log is not None:
        return Path(audit_log).expanduser().resolve()
    state = os.environ.get("VISION_STATE_DIR") or os.environ.get("VCLI_STATE_DIR")
    base = Path(state) if state else (Path.cwd() / ".state")
    return (base / "ssh_bootstrap" / "admin_grants.jsonl").resolve()


def _append_audit(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()


def _append_audit_required(path: Path, record: Mapping[str, Any], *, target_user: str) -> None:
    """Write an audit line or refuse to proceed (used before any mutation)."""
    try:
        _append_audit(path, record)
    except OSError as exc:
        raise RuntimeFailure(
            f"无法写入管理员授权审计日志，拒绝修改 Administrators: {exc}",
            code="SSH_BOOTSTRAP_AUDIT_FAILED",
            source="local",
            retryable=False,
            details={"audit_log": str(path), "target_user": target_user, "changed": False},
        ) from exc


def _append_audit_best_effort(path: Path, record: Mapping[str, Any]) -> str | None:
    try:
        _append_audit(path, record)
    except OSError as exc:
        return str(exc)
    return None


def grant_admin_membership(
    user: str,
    *,
    grant_admin: bool = False,
    confirm_token: str | None = None,
    interactive: bool | None = None,
    runner: Runner | None = None,
    audit_log: str | Path | None = None,
    membership: Mapping[str, Any] | None = None,
    timeout: float = GRANT_TIMEOUT,
) -> dict[str, Any]:
    """Explicitly add ``user`` to the local ``Administrators`` group.

    Safety gates, all of which must pass before any mutation:

    1. ``grant_admin=True`` (there is no default-on path);
    2. ``confirm_token`` exactly equals
       :func:`admin_grant_confirmation_token` for the target user;
    3. the call is interactive (a TTY); non-interactive/silent use is refused;
    4. the process is elevated;
    5. the current membership can be read (so idempotency is verifiable);
    6. an audit record can be written *before* the change.

    Default behavior everywhere else is to leave ``Administrators`` untouched.
    Direct callers get no "unattended" bypass.  The deployment wrapper
    :func:`installer_profile` may call this with ``interactive=True`` only
    after validating the same exact confirmation token and an explicit
    ``grant_admin=True``; that installer path is audited as well.
    """
    clean = _validate_admin_user(user)
    if not grant_admin:
        raise UsageError(
            "默认不修改 Administrators 组。如确需授权，必须显式 grant_admin=True "
            "并提供确认令牌，且仅限交互式管理员会话。",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_REFUSED",
            source="cli",
            details={"changed": False, "target_user": clean},
        )

    expected = admin_grant_confirmation_token(clean)
    if str(confirm_token or "") != expected:
        raise UsageError(
            "确认令牌缺失或不匹配；请显式传入 admin_grant_confirmation_token(user) 生成的令牌",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_CONFIRMATION_REQUIRED",
            source="cli",
            details={"changed": False, "target_user": clean},
        )

    is_interactive = _stdin_is_interactive() if interactive is None else bool(interactive)
    if not is_interactive:
        raise UsageError(
            "拒绝非交互式/静默提升管理员权限。请由管理员在交互式终端中执行；"
            "自动部署应使用已提升的 daemon/service 账户，而不是加入 Administrators。",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_NON_INTERACTIVE",
            source="cli",
            details={"changed": False, "target_user": clean},
        )

    require_admin()

    current = (
        dict(membership)
        if membership is not None
        else admin_membership(runner=runner)
    )
    if not current.get("query_ok"):
        raise RuntimeFailure(
            "无法确认当前 Administrators 组成员资格，拒绝修改",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_UNVERIFIED",
            source="local",
            retryable=False,
            details={
                "changed": False,
                "target_user": clean,
                "probe_error": current.get("error"),
            },
        )

    script = (
        "Add-LocalGroupMember -Group 'Administrators' "
        f"-Member {_ps_quote(clean)} -ErrorAction Stop"
    )
    command = _ps_argv(script)
    command_text = _format_command(command)
    audit_path = _resolve_audit_log(audit_log)
    actor = current.get("user")
    record_base = {
        "event": "ssh_bootstrap.admin_grant",
        "actor": actor,
        "target_user": clean,
        "group": "Administrators",
        "command": command_text,
        "token_verified": True,
        "interactive": True,
        "elevated": True,
        "change_requested": True,
    }

    if current.get("in_administrators"):
        record = dict(record_base)
        record.update(
            ts=_utc_now(),
            changed=False,
            outcome="already_member",
            changes_admin_membership=False,
        )
        _append_audit_required(audit_path, record, target_user=clean)
        return {
            "changed": False,
            "already_member": True,
            "outcome": "already_member",
            "target_user": clean,
            "group": "Administrators",
            "command": command,
            "command_text": command_text,
            "audit_log": str(audit_path),
            "changes_admin_membership": False,
        }

    # Write the intent *before* mutating membership so a crash still leaves an
    # audit trail; never include the confirmation token in the record.
    intent = dict(record_base)
    intent.update(
        ts=_utc_now(),
        changed=False,
        outcome="requested",
        changes_admin_membership=False,
    )
    _append_audit_required(audit_path, intent, target_user=clean)

    try:
        result = (runner or _run)(command, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        failed = dict(record_base)
        failed.update(
            ts=_utc_now(),
            changed=False,
            outcome="failed",
            changes_admin_membership=False,
            error=str(exc),
        )
        _append_audit_best_effort(audit_path, failed)
        raise RuntimeFailure(
            f"Add-LocalGroupMember 启动失败: {exc}",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_FAILED",
            source="local",
            retryable=False,
            details={"target_user": clean, "audit_log": str(audit_path)},
        ) from exc

    code = _returncode(result)
    if code != 0:
        failed = dict(record_base)
        failed.update(
            ts=_utc_now(),
            changed=False,
            outcome="failed",
            changes_admin_membership=False,
            exit_code=code,
            stderr_tail=_tail(_stderr(result)),
        )
        _append_audit_best_effort(audit_path, failed)
        raise RuntimeFailure(
            f"Add-LocalGroupMember 失败 (exit={code})",
            code="SSH_BOOTSTRAP_ADMIN_GRANT_FAILED",
            source="local",
            retryable=False,
            details={
                "target_user": clean,
                "exit_code": code,
                "stderr_tail": failed["stderr_tail"],
                "audit_log": str(audit_path),
            },
        )

    applied = dict(record_base)
    applied.update(
        ts=_utc_now(),
        changed=True,
        outcome="applied",
        changes_admin_membership=True,
    )
    audit_error = _append_audit_best_effort(audit_path, applied)
    result: dict[str, Any] = {
        "changed": True,
        "already_member": False,
        "outcome": "applied",
        "target_user": clean,
        "group": "Administrators",
        "command": command,
        "command_text": command_text,
        "audit_log": str(audit_path),
        "changes_admin_membership": True,
    }
    if audit_error:
        # The intent line was written before the mutation; report that the final
        # outcome line could not be appended instead of pretending success.
        result["audit_error"] = audit_error
    return result


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
