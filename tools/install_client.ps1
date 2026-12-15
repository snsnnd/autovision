#Requires -Version 5.1
<#
.SYNOPSIS
Elevated-once client installer for vcli: OpenSSH client, onedir package, daemon autostart.

.DESCRIPTION
This script is the concrete "unattended field install" entry point. It is
preview-by-default and emits exactly one JSON receipt on stdout.

Flow (with -Apply):
  1. Install the Windows OpenSSH client by default (server only with
     -InstallSshServer) by invoking tools\ssh_bootstrap.ps1.
  2. Copy/unpack the vcli onedir package into -TargetDir and verify
     `vcli --version`.
  3. Register the existing `vcli daemon install-autostart` HIGHEST logon task,
     run it now, and verify /v1/health reports an elevated daemon.
  4. Optionally add an account to Administrators only with explicit
     -GrantAdmin (default off). The grant is audited and read back by the
     bootstrap script.

Important security facts
  * A non-elevated process cannot self-elevate or add itself to
    Administrators. The installer must be launched elevated once.
  * Adding an account to Administrators does NOT remove UAC prompts for future
    elevated launches. The no-per-run-UAC solution is the already-elevated
    daemon/scheduled task registered here (or a service account).
  * -GrantAdmin is never enabled by default and is never silent: it requires
    the explicit switch plus -Apply and an elevated installer.
  * No private keys, passwords, tokens, or certificate material are written or
    printed. The daemon health receipt is sanitized.

.PARAMETER Apply
Execute the install. Without it the script only previews.

.PARAMETER Preview
Explicitly request preview; mutually exclusive with -Apply.

.PARAMETER SourceDir
vcli onedir package directory containing vcli.exe and _internal.

.PARAMETER SourceZip
Optional zip archive of the onedir package (alternative to -SourceDir).

.PARAMETER TargetDir
Install directory. Defaults to %ProgramFiles%\vcli.

.PARAMETER StateDir
Daemon/CLI state directory. Defaults to %LOCALAPPDATA%\vcli\state.

.PARAMETER BinDir / ProjectDir
Optional MVPlatform binary/project paths passed to the registered daemon task.

.PARAMETER ExpectedVersion
Optional expected `vcli --version` value (e.g. 0.1.0). Mismatch fails the install.

.PARAMETER TaskName
Scheduled task name for the daemon autostart. Defaults to VisionCliDaemon.

.PARAMETER DaemonPort
Daemon port for the registered task. 0 (default) lets the daemon choose.

.PARAMETER HealthTimeoutSeconds
How long to wait for /v1/health after starting the task.

.PARAMETER InstallSshServer
Explicitly include OpenSSH.Server + sshd + firewall rule (default: client only).

.PARAMETER GrantAdmin
Explicit, default-off opt-in to add -AdminUser to Administrators (audited).

.PARAMETER AdminUser
Target account for -GrantAdmin. Defaults to the current Windows identity.

.PARAMETER AdminAuditLog
Audit JSONL path for -GrantAdmin (passed to ssh_bootstrap.ps1).

.PARAMETER SshBootstrapScript
Path to ssh_bootstrap.ps1. Defaults to the sibling script.

.PARAMETER SkipSshBootstrap
Skip OpenSSH bootstrap (cannot be combined with -GrantAdmin/-InstallSshServer).

.PARAMETER SkipDaemonAutostart
Skip daemon task registration and health verification.

.PARAMETER Force
Replace an existing target package (a timestamped backup is kept).

.PARAMETER StopDaemonBeforeCopy
Attempt `vcli daemon stop` on the existing target before replacing it.

.PARAMETER SkipSlowProbes
Preview-only CI/test fast path passed to ssh_bootstrap.ps1; rejected with -Apply.

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Preview -SourceDir dist\vcli_onedir -TargetDir C:\vcli

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Apply -SourceDir dist\vcli_onedir -TargetDir C:\vcli -StateDir C:\vcli-state -ExpectedVersion 0.1.0

.EXAMPLE
# Explicit, audited, default-off admin grant (installer is already elevated)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tools\install_client.ps1 -Apply -SourceDir dist\vcli_onedir -GrantAdmin -AdminUser 'CONTOSO\operator'
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Preview,
    [string]$SourceDir = '',
    [string]$SourceZip = '',
    [string]$TargetDir = '',
    [string]$StateDir = '',
    [string]$BinDir = '',
    [string]$ProjectDir = '',
    [string]$ExpectedVersion = '',
    [string]$TaskName = 'VisionCliDaemon',
    [int]$DaemonPort = 0,
    [int]$HealthTimeoutSeconds = 45,
    [int]$SshPort = 22,
    [switch]$InstallSshServer,
    [switch]$GrantAdmin,
    [string]$AdminUser = '',
    [string]$AdminAuditLog = '',
    [string]$SshBootstrapScript = '',
    [switch]$SkipSshBootstrap,
    [switch]$SkipDaemonAutostart,
    [switch]$Force,
    [switch]$StopDaemonBeforeCopy,
    [switch]$SkipSlowProbes
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Write-ResultJson {
    param(
        [Parameter(Mandatory = $true)]
        $Result,
        [int]$ExitCode = 0
    )
    $json = $Result | ConvertTo-Json -Depth 12 -Compress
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

function Format-Command {
    param([string]$Exe, [string[]]$Arguments)
    $parts = @($Exe)
    foreach ($arg in @($Arguments)) {
        if ($null -eq $arg) { continue }
        $text = [string]$arg
        if ($text -match '[\s"]') {
            $parts += ('"' + ($text -replace '"', '\"') + '"')
        } else {
            $parts += $text
        }
    }
    return ($parts -join ' ')
}

function New-Step {
    param(
        [string]$Id,
        [string]$Kind,
        [bool]$Skip,
        [string]$Reason,
        [string]$Command
    )
    return [ordered]@{
        id = $Id
        kind = $Kind
        skip = $Skip
        needed = (-not $Skip)
        reason = $Reason
        command = $Command
    }
}

function Read-TempText {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf -ErrorAction SilentlyContinue)) {
        return ''
    }
    return [System.IO.File]::ReadAllText($Path).Trim()
}

function Invoke-ChildScriptJson {
    param(
        [string]$ScriptPath,
        [hashtable]$Parameters,
        [string]$Label
    )
    if (-not (Test-Path -LiteralPath $ScriptPath -PathType Leaf)) {
        throw ("{0}: script not found: {1}" -f $Label, $ScriptPath)
    }
    $errFile = [System.IO.Path]::GetTempFileName()
    try {
        $LASTEXITCODE = 0
        $outLines = & $ScriptPath @Parameters 2> $errFile
        $exitCode = $LASTEXITCODE
        $outText = (($outLines | Out-String).Trim())
        $errText = Read-TempText -Path $errFile
        $parsed = $null
        if (-not [string]::IsNullOrWhiteSpace($outText)) {
            try { $parsed = $outText | ConvertFrom-Json -ErrorAction Stop } catch { $parsed = $null }
        }
        if ($null -eq $parsed) {
            throw ("{0}: child did not return JSON (exit={1}): {2}" -f $Label, $exitCode, $errText)
        }
        if ($parsed.ok -eq $false -or ($exitCode -ne 0 -and $exitCode -ne $null)) {
            $message = if ($parsed.error) { [string]$parsed.error } else { $errText }
            throw ("{0} failed (exit={1}): {2}" -f $Label, $exitCode, $message)
        }
        return $parsed
    } finally {
        Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-External {
    param(
        [string]$Exe,
        [string[]]$Arguments,
        [string]$Label
    )
    $errFile = [System.IO.Path]::GetTempFileName()
    try {
        $LASTEXITCODE = 0
        $outLines = & $Exe @Arguments 2> $errFile
        $exitCode = $LASTEXITCODE
        return [ordered]@{
            label = $Label
            exit_code = $exitCode
            stdout = (($outLines | Out-String).Trim())
            stderr = (Read-TempText -Path $errFile)
        }
    } catch {
        return [ordered]@{
            label = $Label
            exit_code = 127
            stdout = ''
            stderr = $_.Exception.Message
        }
    } finally {
        Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-ExternalJson {
    param(
        [string]$Exe,
        [string[]]$Arguments,
        [string]$Label
    )
    $res = Invoke-External -Exe $Exe -Arguments $Arguments -Label $Label
    if ($res.exit_code -ne 0) {
        throw ("{0} failed (exit={1}): {2}" -f $Label, $res.exit_code, $res.stderr)
    }
    try {
        $parsed = $res.stdout | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw ("{0} did not return JSON: {1}" -f $Label, $res.stderr)
    }
    if ($parsed.ok -eq $false) {
        throw ("{0} failed: {1}" -f $Label, $parsed.error)
    }
    return $parsed
}

function Resolve-InstallerPaths {
    $resolvedTarget = $TargetDir
    if ([string]::IsNullOrWhiteSpace($resolvedTarget)) {
        $programFiles = $env:ProgramFiles
        if ([string]::IsNullOrWhiteSpace($programFiles)) { $programFiles = 'C:\Program Files' }
        $resolvedTarget = Join-Path $programFiles 'vcli'
    }
    $resolvedTarget = [System.IO.Path]::GetFullPath($resolvedTarget)

    $resolvedState = $StateDir
    if ([string]::IsNullOrWhiteSpace($resolvedState)) {
        $localAppData = $env:LOCALAPPDATA
        if (-not [string]::IsNullOrWhiteSpace($localAppData)) {
            $resolvedState = Join-Path $localAppData 'vcli\state'
        } else {
            $root = $env:ProgramData
            if ([string]::IsNullOrWhiteSpace($root)) { $root = $env:TEMP }
            $resolvedState = Join-Path $root 'vcli\state'
        }
    }
    $resolvedState = [System.IO.Path]::GetFullPath($resolvedState)

    $bootstrap = $SshBootstrapScript
    if ([string]::IsNullOrWhiteSpace($bootstrap)) {
        $bootstrap = Join-Path $PSScriptRoot 'ssh_bootstrap.ps1'
    }
    $bootstrap = [System.IO.Path]::GetFullPath($bootstrap)

    return [ordered]@{
        target = $resolvedTarget
        state = $resolvedState
        bootstrap = $bootstrap
        target_exe = (Join-Path $resolvedTarget 'vcli.exe')
    }
}

function Assert-Source {
    param([string]$Dir, [string]$Zip)
    if (-not [string]::IsNullOrWhiteSpace($Dir) -and -not [string]::IsNullOrWhiteSpace($Zip)) {
        throw '-SourceDir and -SourceZip are mutually exclusive.'
    }
    if ([string]::IsNullOrWhiteSpace($Dir) -and [string]::IsNullOrWhiteSpace($Zip)) {
        throw 'One of -SourceDir or -SourceZip is required.'
    }
    if (-not [string]::IsNullOrWhiteSpace($Zip)) {
        if (-not (Test-Path -LiteralPath $Zip -PathType Leaf)) {
            throw ("Source zip not found: {0}" -f $Zip)
        }
        return
    }
    if (-not (Test-Path -LiteralPath $Dir -PathType Container)) {
        throw ("Source directory not found: {0}" -f $Dir)
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Dir 'vcli.exe') -PathType Leaf)) {
        throw ("Source directory does not contain vcli.exe: {0}" -f $Dir)
    }
}

function Assert-PathRelationship {
    param([string]$Source, [string]$Target)
    if ([string]::IsNullOrWhiteSpace($Source)) { return }
    $src = [System.IO.Path]::GetFullPath($Source).TrimEnd('\')
    $dst = [System.IO.Path]::GetFullPath($Target).TrimEnd('\')
    if ($src -ieq $dst) { throw 'Source and target directories must differ.' }
    if ($dst.StartsWith($src + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'TargetDir must not be inside SourceDir.'
    }
    if ($src.StartsWith($dst + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'SourceDir must not be inside TargetDir.'
    }
}

function Copy-Package {
    param(
        [string]$SourceDir,
        [string]$SourceZip,
        [string]$TargetDir,
        [bool]$ForceEnabled
    )
    $targetExe = Join-Path $TargetDir 'vcli.exe'
    if ((Test-Path -LiteralPath $targetExe -PathType Leaf) -and -not $ForceEnabled) {
        return [ordered]@{
            copied = $false
            skipped = $true
            reason = 'Target already contains vcli.exe; use -Force to replace'
            target_exe = $targetExe
            backup = $null
        }
    }

    $staging = ($TargetDir.TrimEnd('\') + '.staging-' + [System.Guid]::NewGuid().ToString('N'))
    $backup = $null
    $movedOld = $false
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $TargetDir) -ErrorAction Stop | Out-Null
    try {
        if (-not [string]::IsNullOrWhiteSpace($SourceZip)) {
            New-Item -ItemType Directory -Force -Path $staging -ErrorAction Stop | Out-Null
            Expand-Archive -LiteralPath $SourceZip -DestinationPath $staging -Force -ErrorAction Stop
            $hit = Get-ChildItem -LiteralPath $staging -Filter 'vcli.exe' -Recurse -File -ErrorAction Stop | Select-Object -First 1
            if ($null -eq $hit) {
                throw 'Zip did not contain vcli.exe.'
            }
            $packageRoot = $hit.DirectoryName
        } else {
            New-Item -ItemType Directory -Force -Path $staging -ErrorAction Stop | Out-Null
            Get-ChildItem -LiteralPath $SourceDir -Force -ErrorAction Stop | Copy-Item -Destination $staging -Recurse -Force -ErrorAction Stop
            $packageRoot = $staging
        }
        if (-not (Test-Path -LiteralPath (Join-Path $packageRoot 'vcli.exe') -PathType Leaf)) {
            throw 'Staged package does not contain vcli.exe.'
        }

        if (Test-Path -LiteralPath $TargetDir) {
            $timestamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
            $backup = ("{0}.bak-{1}" -f $TargetDir.TrimEnd('\'), $timestamp)
            $suffix = 1
            while (Test-Path -LiteralPath $backup) {
                $backup = ("{0}.bak-{1}-{2}" -f $TargetDir.TrimEnd('\'), $timestamp, $suffix)
                $suffix++
            }
            Move-Item -LiteralPath $TargetDir -Destination $backup -ErrorAction Stop
            $movedOld = $true
        }
        Move-Item -LiteralPath $packageRoot -Destination $TargetDir -ErrorAction Stop
        if (-not (Test-Path -LiteralPath (Join-Path $TargetDir 'vcli.exe') -PathType Leaf)) {
            throw 'Installed target does not contain vcli.exe.'
        }
        return [ordered]@{
            copied = $true
            skipped = $false
            reason = 'Copied package into target directory'
            target_exe = (Join-Path $TargetDir 'vcli.exe')
            backup = $backup
        }
    } catch {
        $failure = $_
        try {
            if (Test-Path -LiteralPath $TargetDir) {
                Remove-Item -LiteralPath $TargetDir -Recurse -Force -ErrorAction SilentlyContinue
            }
            if ($movedOld -and $backup -and (Test-Path -LiteralPath $backup)) {
                Move-Item -LiteralPath $backup -Destination $TargetDir -Force -ErrorAction Stop
            }
        } catch { }
        throw $failure.Exception
    } finally {
        if (Test-Path -LiteralPath $staging) {
            Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Get-VcliVersion {
    param([string]$Exe)
    $res = Invoke-External -Exe $Exe -Arguments @('--version') -Label 'vcli --version'
    if ($res.exit_code -ne 0) {
        throw ("vcli --version failed (exit={0}): {1}" -f $res.exit_code, $res.stderr)
    }
    $text = $res.stdout.Trim()
    if ($text -notmatch 'vcli\s+([^\s]+)') {
        throw ("Unexpected vcli --version output: {0}" -f $text)
    }
    return [ordered]@{
        text = $text
        version = $Matches[1]
    }
}

function Get-SanitizedDaemonStatus {
    param($StatusEnvelope)
    if ($null -eq $StatusEnvelope) { return $null }
    $data = if ($StatusEnvelope.PSObject.Properties.Name -contains 'data') { $StatusEnvelope.data } else { $StatusEnvelope }
    if ($null -eq $data) { return $null }
    return [ordered]@{
        running = $data.running
        pid = $data.pid
        host = $data.host
        port = $data.port
        is_admin = $data.is_admin
        uptime_s = $data.uptime_s
        stale_code = $data.stale_code
    }
}

function Wait-DaemonHealth {
    param(
        [string]$Exe,
        [string[]]$Prefix,
        [int]$TimeoutSeconds
    )
    $deadline = (Get-Date).AddSeconds([Math]::Max(1, $TimeoutSeconds))
    $lastError = 'daemon not running yet'
    $lastStatus = $null
    do {
        try {
            $statusEnvelope = Invoke-ExternalJson -Exe $Exe -Arguments ($Prefix + @('daemon', 'status', '--json')) -Label 'daemon status'
            $lastStatus = Get-SanitizedDaemonStatus -StatusEnvelope $statusEnvelope
            if ($lastStatus -and $lastStatus.running) {
                $hostName = [string]$lastStatus.host
                if ([string]::IsNullOrWhiteSpace($hostName) -or $hostName -eq '0.0.0.0' -or $hostName -eq '::') {
                    $hostName = '127.0.0.1'
                }
                $healthUrl = ("http://{0}:{1}/v1/health" -f $hostName, $lastStatus.port)
                $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 3 -ErrorAction Stop
                if ([bool]$health.ok -and [bool]$health.is_admin) {
                    return [ordered]@{
                        ok = $true
                        health_url = $healthUrl
                        status = $lastStatus
                        health = [ordered]@{
                            ok = [bool]$health.ok
                            is_admin = [bool]$health.is_admin
                            pid = $health.pid
                            host = $health.host
                            port = $health.port
                            uptime_s = $health.uptime_s
                        }
                    }
                }
                if ([bool]$health.ok -and -not [bool]$health.is_admin) {
                    $lastError = 'daemon is running but not elevated; the HIGHEST logon task may not have started'
                }
            }
        } catch {
            $lastError = $_.Exception.Message
        }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    return [ordered]@{
        ok = $false
        error = $lastError
        health_url = $null
        status = $lastStatus
        health = $null
    }
}

$script:FailureContext = $null
try {
    if ($Apply -and $Preview) {
        throw '-Apply and -Preview are mutually exclusive; choose one.'
    }
    if ($Apply -and $SkipSlowProbes) {
        throw '-SkipSlowProbes is preview-only and cannot be combined with -Apply.'
    }
    $isApply = [bool]$Apply
    $elevated = Test-Administrator

    Assert-Source -Dir $SourceDir -Zip $SourceZip
    $paths = Resolve-InstallerPaths
    $effectiveSource = if (-not [string]::IsNullOrWhiteSpace($SourceDir)) { [System.IO.Path]::GetFullPath($SourceDir) } else { '' }
    if ($effectiveSource) {
        Assert-PathRelationship -Source $effectiveSource -Target $paths.target
    }

    if ($SkipSshBootstrap -and ($GrantAdmin -or $InstallSshServer)) {
        throw '-SkipSshBootstrap cannot be combined with -GrantAdmin or -InstallSshServer.'
    }
    if ($GrantAdmin -and [string]::IsNullOrWhiteSpace($AdminUser)) {
        # Let the bootstrap resolve the current identity; no need to duplicate it here.
    }
    if (-not [string]::IsNullOrWhiteSpace($TaskName) -and ($TaskName -match '["\r\n]')) {
        throw 'TaskName contains unsafe characters.'
    }
    if (-not $SkipDaemonAutostart -and [string]::IsNullOrWhiteSpace($TaskName)) {
        throw 'TaskName is required unless -SkipDaemonAutostart is used.'
    }

    $targetExe = $paths.target_exe
    $targetExists = Test-Path -LiteralPath $targetExe -PathType Leaf
    $copyWillSkip = ($targetExists -and -not [bool]$Force)

    # ---- planned steps -------------------------------------------------
    $steps = @()
    $bootstrapArgs = @()
    $bootstrapParams = @{}
    $bootstrapCommand = $null
    if (-not $SkipSshBootstrap) {
        $sshComponents = if ($InstallSshServer) { 'both' } else { 'client' }
        $bootstrapParams = @{ Components = $sshComponents; Port = [int]$SshPort }
        if ($isApply) { $bootstrapParams['Apply'] = $true } else { $bootstrapParams['Preview'] = $true }
        $bootstrapArgs = @(
            $(if ($isApply) { '-Apply' } else { '-Preview' }),
            '-Components', $sshComponents,
            '-Port', [string]$SshPort
        )
        if ($SkipSlowProbes) {
            $bootstrapParams['SkipSlowProbes'] = $true
            $bootstrapArgs += '-SkipSlowProbes'
        }
        if ($GrantAdmin) {
            $bootstrapParams['GrantAdmin'] = $true
            $bootstrapArgs += '-GrantAdmin'
            if (-not [string]::IsNullOrWhiteSpace($AdminUser)) {
                $bootstrapParams['AdminUser'] = $AdminUser
                $bootstrapArgs += @('-AdminUser', $AdminUser)
            }
            if (-not [string]::IsNullOrWhiteSpace($AdminAuditLog)) {
                $bootstrapParams['AuditLog'] = $AdminAuditLog
                $bootstrapArgs += @('-AuditLog', $AdminAuditLog)
            }
        }
        $bootstrapCommand = Format-Command -Exe 'powershell.exe' -Arguments (@(
            '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
            '-File', $paths.bootstrap
        ) + $bootstrapArgs)
        $steps += New-Step -Id 'ssh_bootstrap' -Kind 'powershell' -Skip $false `
            -Reason 'Install OpenSSH (client default; server only with -InstallSshServer)' `
            -Command $bootstrapCommand
    } else {
        $steps += New-Step -Id 'ssh_bootstrap' -Kind 'powershell' -Skip $true `
            -Reason 'Skipped by -SkipSshBootstrap' -Command $null
    }

    if (-not [string]::IsNullOrWhiteSpace($SourceZip)) {
        $copyCommand = ("Expand-Archive -LiteralPath '{0}' -DestinationPath '{1}' -Force" -f $SourceZip, ($paths.target + '.staging'))
    } else {
        $copyCommand = ("Copy-Item -Path '{0}\*' -Destination '{1}' -Recurse -Force" -f $effectiveSource, ($paths.target + '.staging'))
    }
    $steps += New-Step -Id 'copy_package' -Kind 'filesystem' -Skip $copyWillSkip `
        -Reason $(if ($copyWillSkip) { 'Target already contains vcli.exe; use -Force to replace' } else { 'Copy onedir package into TargetDir' }) `
        -Command $copyCommand

    $steps += New-Step -Id 'verify_version' -Kind 'process' -Skip $false `
        -Reason 'Verify the installed vcli.exe runs and reports a version' `
        -Command ('"{0}" --version' -f $targetExe)

    $vcliPrefix = @()
    if (-not [string]::IsNullOrWhiteSpace($BinDir)) { $vcliPrefix += @('--bin-dir', $BinDir) }
    if (-not [string]::IsNullOrWhiteSpace($ProjectDir)) { $vcliPrefix += @('--project-dir', $ProjectDir) }
    if (-not [string]::IsNullOrWhiteSpace($paths.state)) { $vcliPrefix += @('--state-dir', $paths.state) }
    $autostartArgs = $vcliPrefix + @(
        'daemon', 'install-autostart',
        '--task-name', $TaskName,
        '--port', [string]$DaemonPort,
        '--exe', $targetExe,
        '--apply', '--json'
    )
    if ($SkipDaemonAutostart) {
        $steps += New-Step -Id 'daemon_autostart' -Kind 'scheduled_task' -Skip $true `
            -Reason 'Skipped by -SkipDaemonAutostart' -Command $null
        $steps += New-Step -Id 'daemon_health' -Kind 'http' -Skip $true `
            -Reason 'Skipped by -SkipDaemonAutostart' -Command $null
    } else {
        $steps += New-Step -Id 'daemon_autostart' -Kind 'scheduled_task' -Skip $false `
            -Reason 'Register and run the HIGHEST logon task for the elevated daemon' `
            -Command (Format-Command -Exe $targetExe -Arguments $autostartArgs)
        $healthPlan = if ($DaemonPort -gt 0) { "http://127.0.0.1:$DaemonPort/v1/health" } else { 'http://127.0.0.1:<dynamic-from-daemon-status>/v1/health' }
        $steps += New-Step -Id 'daemon_health' -Kind 'http' -Skip $false `
            -Reason 'Verify the daemon is running and elevated (no per-run UAC)' `
            -Command ("(`"{0}`" {1} daemon status --json); Invoke-RestMethod {2}" -f $targetExe, ($vcliPrefix -join ' '), $healthPlan)
    }

    $result = [ordered]@{
        schema_version = 1
        script = 'tools/install_client.ps1'
        ok = $true
        apply = $isApply
        preview = (-not $isApply)
        elevated = $elevated
        source = [ordered]@{
            dir = $effectiveSource
            zip = $(if ($SourceZip) { [System.IO.Path]::GetFullPath($SourceZip) } else { $null })
        }
        target = [ordered]@{
            dir = $paths.target
            exe = $targetExe
            exists = $targetExists
        }
        state_dir = $paths.state
        bin_dir = $(if ($BinDir) { $BinDir } else { $null })
        project_dir = $(if ($ProjectDir) { $ProjectDir } else { $null })
        expected_version = $(if ($ExpectedVersion) { $ExpectedVersion } else { $null })
        steps = $steps
        commands = @($steps | Where-Object { -not $_.skip } | ForEach-Object { $_.command })
        ssh_bootstrap = $null
        package = [ordered]@{
            copied = $false
            skipped = $copyWillSkip
            version = $null
            version_ok = $false
            backup = $null
            target_exe = $targetExe
        }
        daemon = [ordered]@{
            task_name = $TaskName
            registered = $false
            started = $false
            health = $null
            health_url = $null
            status = $null
        }
        admin_membership = [ordered]@{
            requested = [bool]$GrantAdmin
            granted = $false
            changed = $false
            changes_admin_membership = $false
            target_user = $(if ($GrantAdmin) { $AdminUser } else { $null })
            audit_log = $(if ($GrantAdmin -and $AdminAuditLog) { $AdminAuditLog } else { $null })
            note = 'Adding an account to Administrators does not remove UAC prompts for future elevated launches.'
        }
        changed = $false
        changes_admin_membership = $false
        warnings = @()
        note = 'Preview only; no system state was changed. The recommended no-per-run-UAC path is the elevated daemon/scheduled task.'
        uac_note = 'A non-elevated process cannot self-elevate or self-add to Administrators. Run this installer elevated once; Administrators membership alone does not remove UAC prompts.'
    }

    if (-not $isApply) {
        if (-not $SkipSshBootstrap) {
            $result.ssh_bootstrap = Invoke-ChildScriptJson -ScriptPath $paths.bootstrap -Parameters $bootstrapParams -Label 'ssh_bootstrap'
            if ($result.ssh_bootstrap.admin_membership) {
                $result.admin_membership = $result.ssh_bootstrap.admin_membership
                $result.changes_admin_membership = [bool]$result.admin_membership.changes_admin_membership
            }
        }
        Write-ResultJson -Result $result -ExitCode 0
    }

    if (-not $elevated) {
        throw 'Apply requires an elevated PowerShell session (Run as Administrator). Run the installer once elevated, or use -Preview first.'
    }

    # ---- apply: OpenSSH bootstrap (also handles optional admin grant) --
    if (-not $SkipSshBootstrap) {
        $result.ssh_bootstrap = Invoke-ChildScriptJson -ScriptPath $paths.bootstrap -Parameters $bootstrapParams -Label 'ssh_bootstrap'
        if ($result.ssh_bootstrap.admin_membership) {
            $result.admin_membership = $result.ssh_bootstrap.admin_membership
            $result.changes_admin_membership = [bool]$result.admin_membership.changes_admin_membership
        }
    }

    # ---- apply: optional stop + package copy -------------------------
    $script:FailureContext = $null
    if ($StopDaemonBeforeCopy -and (Test-Path -LiteralPath $targetExe -PathType Leaf)) {
        $stop = Invoke-External -Exe $targetExe -Arguments ($vcliPrefix + @('daemon', 'stop', '--json')) -Label 'daemon stop'
        $result.warnings += $(if ($stop.exit_code -eq 0) { 'Stopped existing daemon before replacing package.' } else { ('Existing daemon stop returned exit={0}.' -f $stop.exit_code) })
    }
    $copyResult = Copy-Package -SourceDir $effectiveSource -SourceZip $SourceZip -TargetDir $paths.target -ForceEnabled ([bool]$Force)
    $result.package.copied = [bool]$copyResult.copied
    $result.package.skipped = [bool]$copyResult.skipped
    $result.package.backup = $copyResult.backup
    $script:FailureContext = [ordered]@{
        copied = [bool]$copyResult.copied
        backup = $copyResult.backup
        target = $paths.target
        rolled_back = $false
        restored_from = $null
        rollback_error = $null
        restart_error = $null
        health = $null
    }

    try {
        # ---- apply: verify version -----------------------------------
        $versionResult = Get-VcliVersion -Exe $targetExe
        $result.package.version = $versionResult.version
        $result.package.version_ok = $true
        if (-not [string]::IsNullOrWhiteSpace($ExpectedVersion) -and $versionResult.version -ne $ExpectedVersion) {
            throw ("vcli version mismatch: expected {0}, got {1}" -f $ExpectedVersion, $versionResult.version)
        }

        # ---- apply: daemon autostart + health ------------------------
        if (-not $SkipDaemonAutostart) {
            $autoResult = Invoke-ExternalJson -Exe $targetExe -Arguments $autostartArgs -Label 'daemon install-autostart'
            $autoData = $autoResult.data
            if ($null -eq $autoData -or -not [bool]$autoData.applied) {
                throw 'daemon install-autostart did not report applied=true.'
            }
            $result.daemon.registered = $true
            $result.daemon.task_name = $autoData.task_name
            $result.daemon.autostart = [ordered]@{
                applied = [bool]$autoData.applied
                task_name = $autoData.task_name
                run_level = $autoData.run_level
                schedule = $autoData.schedule
                command = $autoData.command
                schtasks_argv = $autoData.schtasks_argv
            }

            $run = Invoke-External -Exe 'schtasks.exe' -Arguments @('/Run', '/TN', $TaskName) -Label 'schtasks /Run'
            if ($run.exit_code -ne 0) {
                throw ("Unable to start scheduled task {0} (exit={1}): {2}" -f $TaskName, $run.exit_code, $run.stderr)
            }
            $result.daemon.started = $true

            $healthResult = Wait-DaemonHealth -Exe $targetExe -Prefix $vcliPrefix -TimeoutSeconds $HealthTimeoutSeconds
            if (-not $healthResult.ok) {
                throw ("Daemon health verification failed: {0}" -f $healthResult.error)
            }
            $result.daemon.health_url = $healthResult.health_url
            $result.daemon.health = $healthResult.health
            $result.daemon.status = $healthResult.status
        }
    } catch {
        $applyError = $_
        if ([bool]$copyResult.copied -and -not [string]::IsNullOrWhiteSpace([string]$copyResult.backup)) {
            try {
                if (-not $SkipDaemonAutostart) {
                    try {
                        Invoke-External -Exe $targetExe -Arguments ($vcliPrefix + @('daemon', 'stop', '--json')) -Label 'rollback daemon stop' | Out-Null
                    } catch {
                        $script:FailureContext.restart_error = $_.Exception.Message
                    }
                }
                if (Test-Path -LiteralPath $paths.target) {
                    Remove-Item -LiteralPath $paths.target -Recurse -Force
                }
                if (Test-Path -LiteralPath $copyResult.backup) {
                    Move-Item -LiteralPath $copyResult.backup -Destination $paths.target -Force
                }
                $script:FailureContext.rolled_back = $true
                $script:FailureContext.restored_from = $copyResult.backup
                $result.warnings += ('Install failed after replacing the package; restored backup {0}.' -f $copyResult.backup)
                if (-not $SkipDaemonAutostart) {
                    try {
                        $restart = Invoke-External -Exe 'schtasks.exe' -Arguments @('/Run', '/TN', $TaskName) -Label 'rollback schtasks /Run'
                        if ($restart.exit_code -eq 0) {
                            $rollbackHealth = Wait-DaemonHealth -Exe $targetExe -Prefix $vcliPrefix -TimeoutSeconds $HealthTimeoutSeconds
                            $script:FailureContext.health = $rollbackHealth
                        } else {
                            $script:FailureContext.restart_error = ('schtasks /Run exit={0}: {1}' -f $restart.exit_code, $restart.stderr)
                        }
                    } catch {
                        $script:FailureContext.restart_error = $_.Exception.Message
                    }
                }
            } catch {
                $script:FailureContext.rollback_error = $_.Exception.Message
            }
        }
        throw $applyError
    }

    $result.changed = $true
    $result.note = 'Install completed. Host operations now go through the elevated daemon; Administrators is changed only with explicit -GrantAdmin (which does not remove future UAC prompts).'
    Write-ResultJson -Result $result -ExitCode 0
} catch {
    $failure = [ordered]@{
        schema_version = 1
        script = 'tools/install_client.ps1'
        ok = $false
        apply = [bool]$Apply
        preview = (-not [bool]$Apply)
        elevated = $(try { Test-Administrator } catch { $false })
        grant_admin_requested = [bool]$GrantAdmin
        error = $_.Exception.Message
        changes_admin_membership = $false
        uac_note = 'A non-elevated process cannot self-elevate or self-add to Administrators. Administrator group membership alone does not remove UAC prompts.'
    }
    if ($null -ne $script:FailureContext) {
        $failure.package = [ordered]@{
            copied = [bool]$script:FailureContext.copied
            backup = $script:FailureContext.backup
            restored = [bool]$script:FailureContext.rolled_back
            restored_from = $script:FailureContext.restored_from
        }
        $failure.rollback = [ordered]@{
            attempted = [bool]$script:FailureContext.copied
            rolled_back = [bool]$script:FailureContext.rolled_back
            error = $script:FailureContext.rollback_error
            restart_error = $script:FailureContext.restart_error
            health = $script:FailureContext.health
        }
    }
    Write-ResultJson -Result $failure -ExitCode 1
}
