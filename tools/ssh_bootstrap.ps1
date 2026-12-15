#Requires -Version 5.1
<#
.SYNOPSIS
Idempotent Windows OpenSSH detection / install fallback for the vcli client bootstrap.

.DESCRIPTION
This script is the PowerShell fallback for `vision_cli/ssh_bootstrap.py`. It emits
exactly one JSON object on stdout.

Safety model
  * Preview is the default: without -Apply no system state is changed.
  * -Apply installs optional capabilities, enables/starts sshd and, when the
    server component is selected, creates the inbound TCP firewall rule.
  * -Apply requires an elevated PowerShell session and refuses non-elevated use.
  * `Administrators` membership is changed only when -GrantAdmin is explicitly
    supplied together with -Apply. The grant is audited (intent + outcome) and
    read back. It is never enabled by default and never runs silently.
  * Adding an account to Administrators does NOT remove UAC prompts for future
    elevated launches. The recommended unattended path is an already-elevated
    daemon/service/scheduled task; see docs/cli/packaging.md.

.PARAMETER Apply
Execute pending actions. Without it the script only previews.

.PARAMETER Preview
Explicitly request preview; mutually exclusive with -Apply (safer than guessing).

.PARAMETER Components
client (default), server, or both. Server installs sshd and opens the firewall.

.PARAMETER Port
SSH listen/firewall port. Defaults to 22.

.PARAMETER Force
Re-run capability install / service configuration even when detected as done.

.PARAMETER SkipSlowProbes
Preview-only CI/test fast path: skip the slow NetTCPIP/NetSecurity probes and
report their state as unknown. Rejected together with -Apply.

.PARAMETER GrantAdmin
Explicit opt-in: add -AdminUser (default: current user) to the local
Administrators group after the OpenSSH actions. Requires -Apply and elevation.
Writes an audit log and verifies membership on read-back. Default off.

.PARAMETER AdminUser
Target account for -GrantAdmin. Defaults to the current Windows identity.

.PARAMETER AuditLog
Audit JSONL path for -GrantAdmin. Defaults to
%ProgramData%\vcli\ssh_bootstrap\admin_grants.jsonl.

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\ssh_bootstrap.ps1 -Preview
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\ssh_bootstrap.ps1 -Apply -Components client
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\ssh_bootstrap.ps1 -Apply -Components both -Port 22
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\ssh_bootstrap.ps1 -Apply -GrantAdmin -AdminUser 'CONTOSO\operator'
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Preview,
    [ValidateSet('client', 'server', 'both')]
    [string]$Components = 'client',
    [ValidateRange(1, 65535)]
    [int]$Port = 22,
    [switch]$Force,
    [switch]$GrantAdmin,
    [string]$AdminUser = '',
    [string]$AuditLog = '',
    [switch]$SkipSlowProbes
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$ClientCapability = 'OpenSSH.Client~~~~0.0.1.0'
$ServerCapability = 'OpenSSH.Server~~~~0.0.1.0'
$FirewallRuleName = 'OpenSSH-Server-In-TCP'
$FirewallDisplayName = 'OpenSSH Server (sshd)'
$SshdServiceName = 'sshd'
$AdminGroupName = 'Administrators'

function Write-ResultJson {
    param(
        [Parameter(Mandatory = $true)]
        $Result,
        [int]$ExitCode = 0
    )
    $json = $Result | ConvertTo-Json -Depth 10 -Compress
    Write-Output $json
    exit $ExitCode
}

function Test-Administrator {
    try {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
        return [bool]$principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

function Get-RequestedComponents {
    param([string]$Value)
    switch ($Value) {
        'server' { return @('server') }
        'both' { return @('client', 'server') }
        default { return @('client') }
    }
}

function Get-CapabilityState {
    param([string]$Name, [bool]$Elevated)
    $entry = [ordered]@{ name = $Name; state = $null; query_ok = $false; error = $null }
    if (-not $Elevated) {
        # Get-WindowsCapability -Online needs elevation and can take ~30-40s to
        # fail; rely on executable detection in non-elevated previews.
        $entry.error = 'elevation-required'
        return $entry
    }
    try {
        if (-not (Get-Command Get-WindowsCapability -ErrorAction SilentlyContinue)) {
            $entry.error = 'Get-WindowsCapability-unavailable'
            return $entry
        }
        $capability = Get-WindowsCapability -Online -Name $Name -ErrorAction Stop
        if ($null -ne $capability) {
            $entry.state = [string]$capability.State
            $entry.query_ok = $true
        } else {
            $entry.error = 'capability-not-found'
        }
    } catch {
        $entry.error = $_.Exception.Message
    }
    return $entry
}

function Find-Executable {
    param([string]$Name)
    $systemRoot = $env:SystemRoot
    if ([string]::IsNullOrWhiteSpace($systemRoot)) { $systemRoot = 'C:\Windows' }
    $candidate = Join-Path $systemRoot ('System32\OpenSSH\' + $Name)
    if (Test-Path -LiteralPath $candidate -PathType Leaf -ErrorAction SilentlyContinue) {
        return [ordered]@{ name = $Name; present = $true; path = $candidate; source = 'system32' }
    }
    $command = Get-Command $Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $command) {
        return [ordered]@{ name = $Name; present = $true; path = [string]$command.Source; source = 'path' }
    }
    return [ordered]@{ name = $Name; present = $false; path = $null; source = $null }
}

function Get-ServiceState {
    $entry = [ordered]@{ name = 'sshd'; exists = $false; status = $null; start_type = $null; running = $false; automatic = $false; query_ok = $false; error = $null }
    try {
        $service = Get-Service -Name $SshdServiceName -ErrorAction Stop
        if ($null -ne $service) {
            $entry.exists = $true
            $entry.status = [string]$service.Status
            $entry.running = ($service.Status -eq 'Running')
            try { $entry.start_type = [string]$service.StartType } catch { }
            if ($null -eq $entry.start_type) {
                try {
                    $cim = Get-CimInstance -ClassName Win32_Service -Filter "Name='sshd'" -ErrorAction Stop
                    if ($null -ne $cim) { $entry.start_type = [string]$cim.StartMode }
                } catch { }
            }
            $entry.automatic = (([string]$entry.start_type).ToLowerInvariant() -eq 'automatic')
            $entry.query_ok = $true
        }
    } catch {
        $entry.error = $_.Exception.Message
    }
    return $entry
}

function Get-PortState {
    param([int]$ListenPort, [bool]$SkipSlow = $false)
    $entry = [ordered]@{ port = $ListenPort; listening = $false; count = 0; query_ok = $false; error = $null }
    if ($SkipSlow) {
        $entry.error = 'skipped-slow-probe'
        return $entry
    }
    try {
        if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
            $entry.query_ok = $true
            $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $ListenPort -ErrorAction SilentlyContinue)
            $entry.count = $listeners.Count
            $entry.listening = ($listeners.Count -gt 0)
        } else {
            $entry.error = 'NetTCPIP-module-unavailable'
        }
    } catch {
        $entry.error = $_.Exception.Message
    }
    return $entry
}

function Get-FirewallState {
    param([bool]$SkipSlow = $false)
    $entry = [ordered]@{ rule_name = $FirewallRuleName; exists = $false; enabled = $null; direction = $null; action = $null; local_port = $null; query_ok = $false; error = $null }
    if ($SkipSlow) {
        $entry.error = 'skipped-slow-probe'
        return $entry
    }
    try {
        if (-not (Get-Command Get-NetFirewallRule -ErrorAction SilentlyContinue)) {
            $entry.error = 'NetSecurity-module-unavailable'
            return $entry
        }
        $rule = Get-NetFirewallRule -Name $FirewallRuleName -ErrorAction SilentlyContinue | Select-Object -First 1
        $entry.query_ok = $true
        if ($null -ne $rule) {
            $entry.exists = $true
            $entry.enabled = [string]$rule.Enabled
            $entry.direction = [string]$rule.Direction
            $entry.action = [string]$rule.Action
            try {
                $portFilter = $rule | Get-NetFirewallPortFilter
                if ($null -ne $portFilter) { $entry.local_port = [string]$portFilter.LocalPort }
            } catch { }
        }
    } catch {
        $entry.error = $_.Exception.Message
    }
    return $entry
}

function Assert-SafeAdminUser {
    param([string]$User)
    if ([string]::IsNullOrWhiteSpace($User)) { throw 'AdminUser is empty.' }
    if ($User.Length -gt 256) { throw 'AdminUser is too long.' }
    if ($User.StartsWith('-')) { throw "AdminUser must not start with '-'." }
    if ($User -match '[\r\n''"`;$|&<>]') {
        throw 'AdminUser contains unsafe characters (quotes/control/command separators).'
    }
    return $User
}

function Resolve-AdminUser {
    param([string]$User)
    if (-not [string]::IsNullOrWhiteSpace($User)) {
        return (Assert-SafeAdminUser -User $User.Trim())
    }
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    if ($null -eq $current -or [string]::IsNullOrWhiteSpace([string]$current.Name)) {
        throw 'Unable to determine the current Windows user for -GrantAdmin.'
    }
    return (Assert-SafeAdminUser -User ([string]$current.Name).Trim())
}

function Resolve-AdminTargetSid {
    param([string]$User)
    try {
        $account = New-Object System.Security.Principal.NTAccount($User)
        $sid = $account.Translate([System.Security.Principal.SecurityIdentifier])
        return [string]$sid.Value
    } catch {
        return $null
    }
}

function Copy-OrderedRecord {
    param($Record)
    $copy = [ordered]@{}
    foreach ($key in $Record.Keys) {
        $copy[$key] = $Record[$key]
    }
    return $copy
}

function Get-AdminMembershipState {
    param([string]$TargetUser)
    $state = [ordered]@{
        group = 'Administrators'
        query_ok = $false
        error = $null
        user = $null
        user_sid = $null
        target_user = $TargetUser
        target_sid = $null
        target_in_group = $null
        member_count = $null
        members = @()
    }
    try {
        $current = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $state.user = [string]$current.Name
        $state.user_sid = [string]$current.User.Value
        $state.target_sid = Resolve-AdminTargetSid -User $TargetUser
        $group = Get-LocalGroup -SID 'S-1-5-32-544' -ErrorAction Stop
        $rawMembers = @(Get-LocalGroupMember -Group $group -ErrorAction Stop)
        $members = @()
        $targetInGroup = $false
        foreach ($member in $rawMembers) {
            $sid = [string]$member.SID.Value
            $name = [string]$member.Name
            $members += [ordered]@{ name = $name; sid = $sid }
            if ($state.target_sid -and $sid -eq $state.target_sid) {
                $targetInGroup = $true
            } elseif (-not $state.target_sid -and $name -ieq $TargetUser) {
                $targetInGroup = $true
            }
        }
        $state.members = $members
        $state.member_count = $members.Count
        $state.target_in_group = [bool]$targetInGroup
        $state.query_ok = $true
    } catch {
        $state.error = $_.Exception.Message
    }
    return $state
}

function Resolve-AdminAuditPath {
    param([string]$Path)
    if (-not [string]::IsNullOrWhiteSpace($Path)) {
        return [System.IO.Path]::GetFullPath($Path)
    }
    $root = $env:ProgramData
    if ([string]::IsNullOrWhiteSpace($root)) { $root = $env:TEMP }
    if ([string]::IsNullOrWhiteSpace($root)) {
        throw 'Unable to determine an audit log directory.'
    }
    return (Join-Path $root 'vcli\ssh_bootstrap\admin_grants.jsonl')
}

function Write-AdminAudit {
    param([string]$Path, $Record)
    $dir = Split-Path -Parent $Path
    if (-not [string]::IsNullOrWhiteSpace($dir)) {
        New-Item -ItemType Directory -Force -Path $dir -ErrorAction Stop | Out-Null
    }
    $json = ($Record | ConvertTo-Json -Depth 8 -Compress)
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::AppendAllText($Path, ($json + "`r`n"), $utf8)
}

function Invoke-AdminGrant {
    param(
        [string]$TargetUser,
        [string]$AuditPath,
        [bool]$Elevated
    )
    $state = Get-AdminMembershipState -TargetUser $TargetUser
    if (-not $state.query_ok) {
        throw ("Unable to verify Administrators membership; refusing to modify: {0}" -f $state.error)
    }
    $record = [ordered]@{
        event = 'ssh_bootstrap.admin_grant'
        ts = (Get-Date).ToUniversalTime().ToString('o')
        actor = $state.user
        target_user = $TargetUser
        target_sid = $state.target_sid
        group = 'Administrators'
        command = ("Add-LocalGroupMember -Group 'Administrators' -Member '{0}'" -f $TargetUser)
        token_verified = $false
        interactive = $false
        installer = $true
        elevated = $Elevated
        changes_admin_membership = $false
    }
    if ($state.target_in_group) {
        $record.outcome = 'already_member'
        $record.changed = $false
        Write-AdminAudit -Path $AuditPath -Record $record
        return [ordered]@{
            changed = $false
            already_member = $true
            outcome = 'already_member'
            target_user = $TargetUser
            readback = $state
        }
    }

    $record.outcome = 'requested'
    $record.changed = $false
    Write-AdminAudit -Path $AuditPath -Record $record

    try {
        Add-LocalGroupMember -Group $AdminGroupName -Member $TargetUser -ErrorAction Stop
    } catch {
        $failed = Copy-OrderedRecord -Record $record
        $failed.ts = (Get-Date).ToUniversalTime().ToString('o')
        $failed.outcome = 'failed'
        $failed.error = $_.Exception.Message
        try { Write-AdminAudit -Path $AuditPath -Record $failed } catch { }
        throw
    }

    $readback = Get-AdminMembershipState -TargetUser $TargetUser
    if (-not $readback.query_ok) {
        throw ("Add-LocalGroupMember ran but membership read-back failed: {0}" -f $readback.error)
    }
    if (-not $readback.target_in_group) {
        throw 'Add-LocalGroupMember ran but the target user was not found in Administrators on read-back.'
    }

    $applied = Copy-OrderedRecord -Record $record
    $applied.ts = (Get-Date).ToUniversalTime().ToString('o')
    $applied.outcome = 'applied'
    $applied.changed = $true
    $applied.changes_admin_membership = $true
    $auditError = $null
    try {
        Write-AdminAudit -Path $AuditPath -Record $applied
    } catch {
        $auditError = $_.Exception.Message
    }
    return [ordered]@{
        changed = $true
        already_member = $false
        outcome = 'applied'
        target_user = $TargetUser
        audit_error = $auditError
        readback = $readback
    }
}

function Invoke-Detection {
    param(
        [string[]]$RequestedComponents,
        [int]$ListenPort,
        [bool]$SkipSlowProbesEnabled = $false
    )
    $executables = [ordered]@{}
    foreach ($name in @('ssh.exe', 'scp.exe', 'ssh-keygen.exe', 'sftp.exe', 'sshd.exe')) {
        $executables[$name.Substring(0, $name.Length - 4)] = Find-Executable -Name $name
    }

    $elevated = Test-Administrator
    $capabilities = [ordered]@{
        client = Get-CapabilityState -Name $ClientCapability -Elevated $elevated
        server = Get-CapabilityState -Name $ServerCapability -Elevated $elevated
    }
    $service = Get-ServiceState
    $port = Get-PortState -ListenPort $ListenPort -SkipSlow $SkipSlowProbesEnabled
    $firewall = Get-FirewallState -SkipSlow $SkipSlowProbesEnabled

    $clientPresent = (
        $executables['ssh'].present -and
        $executables['scp'].present -and
        $executables['ssh-keygen'].present
    )
    $clientSystem32 = (
        ($executables['ssh'].source -eq 'system32') -and
        ($executables['scp'].source -eq 'system32') -and
        ($executables['ssh-keygen'].source -eq 'system32')
    )
    $clientInstalled = [bool]($capabilities.client.state -eq 'Installed' -or ($clientPresent -and $clientSystem32))
    $serverInstalled = [bool](($capabilities.server.state -eq 'Installed' -or $executables['sshd'].present) -and $service.exists)

    $warnings = @()
    if (-not $capabilities.client.query_ok -and -not $capabilities.server.query_ok) {
        $warnings += 'Get-WindowsCapability unavailable (elevation required, or blocked by group policy / Windows Update)'
    }
    if ($port.listening -and -not $service.running) {
        $warnings += ("Port {0} is listening but sshd is not running; possible port conflict" -f $ListenPort)
    }
    if ($firewall.query_ok -and -not $firewall.exists) {
        $warnings += ("Firewall rule {0} not found; remote clients may fail to connect" -f $FirewallRuleName)
    }

    return [ordered]@{
        platform = 'windows'
        elevated = $elevated
        executables = $executables
        capabilities = $capabilities
        service = $service
        port = $port
        firewall = $firewall
        client_ready = [bool]$clientPresent
        client_installed = $clientInstalled
        server_installed = $serverInstalled
        warnings = $warnings
    }
}

function New-Action {
    param(
        [string]$Id,
        [string]$Kind,
        [string]$Component,
        [bool]$Needed,
        [string]$Reason,
        [string]$CommandText
    )
    return [ordered]@{
        id = $Id
        kind = $Kind
        component = $Component
        needed = $Needed
        skip = (-not $Needed)
        reason = $Reason
        command = $CommandText
    }
}

function Get-PlannedActions {
    param(
        $Detected,
        [string[]]$RequestedComponents,
        [int]$ListenPort,
        [bool]$ForceEnabled
    )
    $actions = @()

    if ($RequestedComponents -contains 'client') {
        $needed = [bool]($ForceEnabled -or (-not ($Detected.client_installed -or $Detected.client_ready)))
        if ($Detected.client_installed) { $reason = 'OpenSSH.Client already installed' }
        elseif ($Detected.client_ready) { $reason = 'ssh/scp/ssh-keygen already available; use -Force to install the Windows capability' }
        else { $reason = 'OpenSSH.Client is missing' }
        $actions += New-Action -Id 'install_client' -Kind 'windows_capability' -Component 'client' `
            -Needed $needed -Reason $reason `
            -CommandText ("Add-WindowsCapability -Online -Name '{0}'" -f $ClientCapability)
    }

    if ($RequestedComponents -contains 'server') {
        $installServerNeeded = [bool]($ForceEnabled -or -not $Detected.server_installed)
        $actions += New-Action -Id 'install_server' -Kind 'windows_capability' -Component 'server' `
            -Needed $installServerNeeded `
            -Reason $(if ($installServerNeeded) { 'OpenSSH.Server or sshd service is missing' } else { 'OpenSSH.Server and sshd service already exist' }) `
            -CommandText ("Add-WindowsCapability -Online -Name '{0}'" -f $ServerCapability)

        $setStartupNeeded = [bool]($ForceEnabled -or $installServerNeeded -or (-not $Detected.service.exists) -or (-not $Detected.service.automatic))
        $actions += New-Action -Id 'set_service_startup' -Kind 'service' -Component 'server' `
            -Needed $setStartupNeeded `
            -Reason $(if ($setStartupNeeded) { 'sshd startup type is not Automatic' } else { 'sshd startup type is Automatic' }) `
            -CommandText "Set-Service -Name 'sshd' -StartupType Automatic"

        $startNeeded = [bool]($ForceEnabled -or $installServerNeeded -or (-not $Detected.service.exists) -or (-not $Detected.service.running))
        $actions += New-Action -Id 'start_service' -Kind 'service' -Component 'server' `
            -Needed $startNeeded `
            -Reason $(if ($startNeeded) { 'sshd service is not running' } else { 'sshd service is already running' }) `
            -CommandText "Start-Service -Name 'sshd'"

        $firewallNeeded = [bool]($ForceEnabled -or $installServerNeeded -or (-not $Detected.firewall.exists))
        $actions += New-Action -Id 'firewall_rule' -Kind 'firewall' -Component 'server' `
            -Needed $firewallNeeded `
            -Reason $(if ($firewallNeeded) { ("Inbound TCP {0} firewall rule is missing" -f $ListenPort) } else { 'Firewall rule already exists' }) `
            -CommandText ("New-NetFirewallRule -Name '{0}' -DisplayName '{1}' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort {2}" -f $FirewallRuleName, $FirewallDisplayName, $ListenPort)
    }

    return $actions
}

function Invoke-Action {
    param(
        $Action,
        [int]$ListenPort,
        [string]$AdminTargetUser,
        [string]$AdminAuditPath,
        [bool]$Elevated
    )
    switch ($Action.id) {
        'install_client' {
            Add-WindowsCapability -Online -Name $ClientCapability -ErrorAction Stop | Out-Null
        }
        'install_server' {
            Add-WindowsCapability -Online -Name $ServerCapability -ErrorAction Stop | Out-Null
        }
        'set_service_startup' {
            Set-Service -Name $SshdServiceName -StartupType Automatic -ErrorAction Stop
        }
        'start_service' {
            $service = Get-Service -Name $SshdServiceName -ErrorAction Stop
            if ($service.Status -ne 'Running') {
                Start-Service -Name $SshdServiceName -ErrorAction Stop
            }
        }
        'firewall_rule' {
            if (-not (Get-Command New-NetFirewallRule -ErrorAction SilentlyContinue)) {
                throw 'NetSecurity module unavailable'
            }
            $rule = Get-NetFirewallRule -Name $FirewallRuleName -ErrorAction SilentlyContinue
            if ($null -eq $rule) {
                New-NetFirewallRule -Name $FirewallRuleName -DisplayName $FirewallDisplayName `
                    -Enabled True -Direction Inbound -Protocol TCP -Action Allow `
                    -LocalPort $ListenPort -ErrorAction Stop | Out-Null
            }
        }
        'grant_admin' {
            return (Invoke-AdminGrant -TargetUser $AdminTargetUser -AuditPath $AdminAuditPath -Elevated $Elevated)
        }
        default {
            throw ("Unknown action: {0}" -f $Action.id)
        }
    }
    return $null
}

try {
    if ($Apply -and $Preview) {
        throw '-Apply and -Preview are mutually exclusive; choose one.'
    }
    if ($Apply -and $SkipSlowProbes) {
        throw '-SkipSlowProbes is preview-only and cannot be combined with -Apply.'
    }

    $isApply = [bool]$Apply
    $requestedComponents = @(Get-RequestedComponents -Value $Components)
    $elevated = Test-Administrator
    $grantAdminRequested = [bool]$GrantAdmin
    $effectiveAdminUser = Resolve-AdminUser -User $AdminUser
    $adminAuditPath = Resolve-AdminAuditPath -Path $AuditLog
    $adminState = Get-AdminMembershipState -TargetUser $effectiveAdminUser
    $detected = Invoke-Detection -RequestedComponents $requestedComponents -ListenPort $Port -SkipSlowProbesEnabled ([bool]$SkipSlowProbes)
    $detected['admin_membership'] = $adminState
    $actions = @(Get-PlannedActions -Detected $detected -RequestedComponents $requestedComponents -ListenPort $Port -ForceEnabled ([bool]$Force))
    if ($grantAdminRequested) {
        $grantNeeded = -not [bool]$adminState.target_in_group
        if (-not $adminState.query_ok) {
            $grantReason = 'Unable to verify Administrators membership; apply will refuse before mutating'
        } elseif ($grantNeeded) {
            $grantReason = 'Explicit -GrantAdmin requested; target user is not in Administrators'
        } else {
            $grantReason = 'Target user is already in Administrators; no change needed'
        }
        $actions += New-Action -Id 'grant_admin' -Kind 'local_group' -Component 'admin' `
            -Needed $grantNeeded -Reason $grantReason `
            -CommandText ("Add-LocalGroupMember -Group 'Administrators' -Member '{0}'" -f $effectiveAdminUser)
    }
    $pending = @($actions | Where-Object { -not $_.skip })

    $result = [ordered]@{
        schema_version = 1
        script = 'tools/ssh_bootstrap.ps1'
        ok = $true
        apply = $isApply
        preview = (-not $isApply)
        components = $requestedComponents
        port = $Port
        elevated = $elevated
        detected = $detected
        actions = $actions
        commands = @($pending | ForEach-Object { $_.command })
        skipped = @($actions | Where-Object { $_.skip } | ForEach-Object { $_.id })
        requires_admin = ($pending.Count -gt 0)
        changed = $false
        applied_actions = @()
        verification = $null
        admin_membership = [ordered]@{
            requested = $grantAdminRequested
            granted = $false
            changed = $false
            target_user = $effectiveAdminUser
            audit_log = $adminAuditPath
            already_member = $(if ($grantAdminRequested) { [bool]$adminState.target_in_group } else { $null })
            query_ok = [bool]$adminState.query_ok
            preview = (-not $isApply)
            changes_admin_membership = $false
            note = 'Adding an account to Administrators does not remove UAC prompts for future elevated launches.'
        }
        changes_admin_membership = $false
        admin_membership_policy = 'read_only_by_default'
        note = 'Preview only; no system state was changed. Administrators is changed only with explicit -GrantAdmin and -Apply.'
    }

    if (-not $isApply) {
        Write-ResultJson -Result $result -ExitCode 0
    }

    if ($pending.Count -eq 0) {
        $result.changed = $false
        if ($grantAdminRequested -and $result.admin_membership.already_member) {
            $result.note = 'Already idempotent: no pending actions; target user is already in Administrators.'
        } else {
            $result.note = 'Already idempotent: no pending actions.'
        }
        Write-ResultJson -Result $result -ExitCode 0
    }

    if (-not $elevated) {
        throw 'Apply requires an elevated PowerShell session (Run as Administrator).'
    }

    $applied = @()
    foreach ($action in $pending) {
        try {
            $actionOutcome = Invoke-Action -Action $action -ListenPort $Port `
                -AdminTargetUser $effectiveAdminUser -AdminAuditPath $adminAuditPath -Elevated $elevated
            $entry = [ordered]@{ id = $action.id; ok = $true; error = $null }
            if ($null -ne $actionOutcome) {
                $entry.outcome = $actionOutcome
                if ($action.id -eq 'grant_admin') {
                    $result.admin_membership.granted = [bool]$actionOutcome.changed
                    $result.admin_membership.changed = [bool]$actionOutcome.changed
                    $result.admin_membership.changes_admin_membership = [bool]$actionOutcome.changed
                    $result.admin_membership.already_member = [bool]$actionOutcome.already_member
                    $result.admin_membership.readback = $actionOutcome.readback
                    if ($actionOutcome.audit_error) {
                        $result.admin_membership.audit_error = $actionOutcome.audit_error
                    }
                }
            }
            $applied += $entry
        } catch {
            $applied += [ordered]@{ id = $action.id; ok = $false; error = $_.Exception.Message }
            $result.ok = $false
            $result.changed = $true
            $result.applied_actions = $applied
            $result.error = ("Action {0} failed: {1}" -f $action.id, $_.Exception.Message)
            Write-ResultJson -Result $result -ExitCode 1
        }
    }

    $result.changed = ($applied.Count -gt 0)
    $result.applied_actions = $applied
    $verification = Invoke-Detection -RequestedComponents $requestedComponents -ListenPort $Port -SkipSlowProbesEnabled ([bool]$SkipSlowProbes)
    $verification['admin_membership'] = Get-AdminMembershipState -TargetUser $effectiveAdminUser
    $result.verification = $verification
    $result.note = 'Apply completed. Administrators is changed only with explicit -GrantAdmin; this does not remove UAC prompts for future elevated launches.'
    Write-ResultJson -Result $result -ExitCode 0
} catch {
    $failure = [ordered]@{
        schema_version = 1
        script = 'tools/ssh_bootstrap.ps1'
        ok = $false
        apply = [bool]$Apply
        preview = (-not [bool]$Apply)
        grant_admin_requested = [bool]$GrantAdmin
        error = $_.Exception.Message
        changes_admin_membership = $false
        admin_membership_policy = 'read_only_by_default'
    }
    Write-ResultJson -Result $failure -ExitCode 1
}
