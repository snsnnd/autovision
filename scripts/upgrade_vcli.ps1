#Requires -Version 5.1
<#
.SYNOPSIS
Crash-safe, layout-versioned upgrade for the vcli Windows package.

.DESCRIPTION
Maintains this layout:

  <Root>\releases\<version>-<stamp>\vcli.exe
  <Root>\current  -> releases\<...>      (directory junction)
  <Root>\upgrade\journal.json            (write-ahead transaction log)
  <Root>\upgrade\lock                    (exclusive upgrade lock)

An upgrade stages a new release, verifies it in place, swaps the `current`
junction, restarts the elevated daemon and health-checks it. Any interruption
before the journal is COMMITTED is rolled back on the next run (`-Recover`):
the previous junction and the previous scheduled-task command are restored.
The state directory is never moved, rewritten or deleted.

Modes:
  preview (default)  inspect layout, pending journal, daemon and active jobs
  -Apply             perform an upgrade / first install (requires admin)
  -Recover           clean up or roll back an interrupted upgrade
  -Migrate           one-time conversion of an existing flat install into
                     releases/+current. Without -Migrate a flat layout is
                     rejected with instructions.

Exit codes:
  0  success / preview
  1  failed before the switch (target layout untouched)
  2  failed after the switch and rolled back to the previous release
  3  needs manual intervention (lock held / recovery or task failure);
     read <Root>\upgrade\journal.json
#>
[CmdletBinding()]
param(
    [string]$Root = 'D:\vcli',
    [string]$Zip = '',
    [string]$SourceDir = '',
    [string]$SourceRoot = '',
    [switch]$Migrate,
    [switch]$Apply,
    [switch]$Preview,
    [switch]$Recover,
    [string]$ExpectedVersion = '',
    [string]$StateDir = '',
    [string]$BinDir = '',
    [string]$ProjectDir = '',
    [string]$TaskName = 'VisionCliDaemon',
    [int]$DaemonPort = 0,
    [int]$HealthTimeoutSeconds = 45,
    [int]$KeepReleases = 2,
    [switch]$Force,
    [switch]$SkipDaemon,
    [switch]$SkipTask,
    [switch]$StateBackup,
    [switch]$NoElevationCheck,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'

$script:Actions = New-Object System.Collections.ArrayList
$script:Warnings = New-Object System.Collections.ArrayList
$script:RolledBack = $false
$script:Manual = $false
$script:LockHandle = $null
$script:JournalObject = $null
$script:Result = [ordered]@{
    schema_version = 1
    script = 'scripts/upgrade_vcli.ps1'
    ok = $true
    mode = $null
    applied = $false
    root = $null
    state_dir = $null
    task_name = $null
    from_release = $null
    to_release = $null
    state_backup = $null
    journal = $null
    daemon = $null
    rolled_back = $false
    actions = @()
    warnings = @()
    error = $null
    exit_code = 0
    started_at = (Get-Date).ToString('o')
    finished_at = $null
}

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

function Get-FullPath {
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $null }
    $full = [IO.Path]::GetFullPath($Path)
    $trimmed = $full.TrimEnd('\', '/')
    if ($trimmed -match '^[A-Za-z]:$') { return ($trimmed + '\') }
    return $trimmed
}

function Test-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Add-Action {
    param([string]$Id, [string]$Detail)
    [void]$script:Actions.Add([ordered]@{ id = $Id; detail = $Detail })
}

function Add-Warning {
    param([string]$Message)
    [void]$script:Warnings.Add($Message)
}

function Test-PathInside {
    param([string]$Child, [string]$Parent)
    $c = (Get-FullPath $Child).ToLowerInvariant()
    $p = (Get-FullPath $Parent).ToLowerInvariant()
    return ($c -eq $p) -or $c.StartsWith($p + '\')
}

function Test-SamePath {
    param([string]$Left, [string]$Right)
    return ((Get-FullPath $Left).ToLowerInvariant() -eq (Get-FullPath $Right).ToLowerInvariant())
}

function Get-ItemSafe {
    param([string]$Path)
    return (Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue)
}

function Test-ReparsePoint {
    param([string]$Path)
    $item = Get-ItemSafe $Path
    if ($null -eq $item) { return $false }
    return [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

function Test-JunctionExists {
    param([string]$Path)
    $item = Get-ItemSafe $Path
    return ($null -ne $item -and [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint))
}

function Get-JunctionTarget {
    param([string]$Path)
    $item = Get-ItemSafe $Path
    if ($null -eq $item) { return $null }
    $target = @($item.Target) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } | Select-Object -First 1
    if ($null -eq $target) { return $null }
    return (Get-FullPath ([string]$target))
}

function Remove-JunctionAt {
    param([string]$Path)
    if (-not (Test-JunctionExists $Path)) { return }
    [IO.Directory]::Delete($Path)
}

function Remove-PathForcibly {
    param([string]$Path)
    if ($null -eq (Get-ItemSafe $Path)) { return }
    if (Test-JunctionExists $Path) {
        [IO.Directory]::Delete($Path)
        return
    }
    Remove-Item -LiteralPath $Path -Recurse -Force
}

function New-JunctionAt {
    param([string]$Path, [string]$Target)
    if ($null -ne (Get-ItemSafe $Path)) {
        throw ("Junction path already exists: {0}" -f $Path)
    }
    $parent = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    New-Item -ItemType Junction -Path $Path -Target $Target | Out-Null
}

function Invoke-Captured {
    param([string]$Exe, [string[]]$Arguments)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $Exe @Arguments 2>&1
        $code = $LASTEXITCODE
        return [pscustomobject]@{
            exit_code = $code
            output = (($output | ForEach-Object { [string]$_ }) -join "`n")
        }
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Invoke-SchTasks {
    param([string[]]$Arguments)
    return (Invoke-Captured 'schtasks.exe' $Arguments)
}

function Get-ArgValue {
    param([string]$Text, [string]$Flag)
    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    $pattern = [regex]::Escape($Flag) + '\s+(?:"([^"]+)"|(\S+))'
    $m = [regex]::Match($Text, $pattern)
    if (-not $m.Success) { return $null }
    if ($m.Groups[1].Success) { return $m.Groups[1].Value }
    return $m.Groups[2].Value
}

function Get-TaskInfo {
    $result = Invoke-Captured 'schtasks.exe' @('/Query', '/TN', $TaskName, '/XML')
    if ($result.exit_code -ne 0) { return $null }
    $text = $result.output
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    try { [xml]$doc = $text } catch { return $null }
    $execs = @($doc.Task.Actions.Exec)
    if ($execs.Count -eq 0) { return $null }
    $exec = $execs[0]
    $command = [string]$exec.Command
    $arguments = [string]$exec.Arguments
    return [pscustomobject]@{
        command = $command
        arguments = $arguments
        command_line = ((@($command, $arguments) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }) -join ' ')
        state_dir = Get-ArgValue $arguments '--state-dir'
        bin_dir = Get-ArgValue $arguments '--bin-dir'
        project_dir = Get-ArgValue $arguments '--project-dir'
        port = Get-ArgValue $arguments '--port'
    }
}

function Quote-Token {
    param([string]$Value)
    if ($Value -match '["\r\n]') {
        throw ("Unsafe character in command token: {0}" -f $Value)
    }
    return '"' + $Value + '"'
}

function New-TaskCommand {
    param([string]$Exe, [string]$Bin, [string]$Project, [string]$State, [int]$Port)
    $parts = New-Object 'System.Collections.Generic.List[string]'
    $parts.Add((Quote-Token $Exe))
    $parts.Add('--no-elevate')
    if (-not [string]::IsNullOrWhiteSpace($Bin)) {
        $parts.Add('--bin-dir'); $parts.Add((Quote-Token $Bin))
    }
    if (-not [string]::IsNullOrWhiteSpace($Project)) {
        $parts.Add('--project-dir'); $parts.Add((Quote-Token $Project))
    }
    if (-not [string]::IsNullOrWhiteSpace($State)) {
        $parts.Add('--state-dir'); $parts.Add((Quote-Token $State))
    }
    $parts.Add('daemon'); $parts.Add('run'); $parts.Add('--port'); $parts.Add([string]$Port)
    return ($parts -join ' ')
}

function Write-ResultAndExit {
    param([int]$ExitCode)
    $script:Result.ok = ($ExitCode -eq 0)
    $script:Result.exit_code = $ExitCode
    $script:Result.finished_at = (Get-Date).ToString('o')
    $script:Result.actions = @($script:Actions)
    $script:Result.warnings = @($script:Warnings)
    if ($Json) {
        $script:Result | ConvertTo-Json -Depth 16
        exit $ExitCode
    }
    $state = if ($script:Result.ok) { 'OK' } else { 'FAILED' }
    Write-Output ("[upgrade_vcli] {0} mode={1} exit={2}" -f $state, $script:Result.mode, $ExitCode)
    Write-Output ("  root={0}" -f $script:Result.root)
    Write-Output ("  state_dir={0}" -f $script:Result.state_dir)
    if ($script:Result.from_release) { Write-Output ("  from={0}" -f $script:Result.from_release) }
    if ($script:Result.to_release) { Write-Output ("  to={0}" -f $script:Result.to_release) }
    if ($script:Result.state_backup) { Write-Output ("  state_backup={0}" -f $script:Result.state_backup) }
    if ($script:Result.journal) { Write-Output ("  journal={0}" -f $script:Result.journal) }
    foreach ($action in $script:Actions) { Write-Output ("  - {0}: {1}" -f $action.id, $action.detail) }
    foreach ($warning in $script:Warnings) { Write-Output ("  ! {0}" -f $warning) }
    if (-not $script:Result.ok -and $script:Result.error) { Write-Output ("  error: {0}" -f $script:Result.error) }
    exit $ExitCode
}

function Install-Task {
    param([string]$Command)
    $result = Invoke-SchTasks @('/Create', '/TN', $TaskName, '/TR', $Command, '/SC', 'ONLOGON', '/RL', 'HIGHEST', '/F')
    if ($result.exit_code -ne 0) {
        throw ("schtasks /Create failed (exit={0}): {1}" -f $result.exit_code, $result.output)
    }
}

function Remove-TaskIfExists {
    if ($null -eq (Get-TaskInfo)) { return }
    $result = Invoke-SchTasks @('/Delete', '/TN', $TaskName, '/F')
    if ($result.exit_code -ne 0) {
        throw ("schtasks /Delete failed (exit={0}): {1}" -f $result.exit_code, $result.output)
    }
}

function Set-TaskEnabled {
    param([bool]$Enabled)
    if ($null -eq (Get-TaskInfo)) { return }
    $flag = if ($Enabled) { '/ENABLE' } else { '/DISABLE' }
    $result = Invoke-SchTasks @('/Change', '/TN', $TaskName, $flag)
    if ($result.exit_code -ne 0) {
        throw ("schtasks /Change {0} failed (exit={1}): {2}" -f $flag, $result.exit_code, $result.output)
    }
}

function Start-ScheduledTaskNow {
    if ($null -eq (Get-TaskInfo)) { throw ("Scheduled task not found: {0}" -f $TaskName) }
    $result = Invoke-SchTasks @('/Run', '/TN', $TaskName)
    if ($result.exit_code -ne 0) {
        throw ("schtasks /Run failed (exit={0}): {1}" -f $result.exit_code, $result.output)
    }
}

function Get-VcliVersion {
    param([string]$Exe)
    $result = Invoke-Captured $Exe @('--version')
    if ($result.exit_code -ne 0) {
        throw ("vcli --version failed (exit={0}): {1}" -f $result.exit_code, $result.output)
    }
    $text = $result.output.Trim()
    $m = [regex]::Match($text, 'vcli\s+([^\s]+)')
    if (-not $m.Success) {
        throw ("Unexpected vcli --version output: {0}" -f $text)
    }
    return [ordered]@{ text = $text; version = $m.Groups[1].Value }
}

function Get-VcliPrefixArgs {
    $args = New-Object 'System.Collections.Generic.List[string]'
    if (-not [string]::IsNullOrWhiteSpace($BinDir)) { $args.Add('--bin-dir'); $args.Add($BinDir) }
    if (-not [string]::IsNullOrWhiteSpace($ProjectDir)) { $args.Add('--project-dir'); $args.Add($ProjectDir) }
    if (-not [string]::IsNullOrWhiteSpace($StateDir)) { $args.Add('--state-dir'); $args.Add($StateDir) }
    return $args.ToArray()
}

function Get-DaemonData {
    param([string]$Exe)
    if ([string]::IsNullOrWhiteSpace($Exe) -or -not (Test-Path -LiteralPath $Exe -PathType Leaf)) { return $null }
    $all = @(Get-VcliPrefixArgs) + @('daemon', 'status', '--json')
    $result = Invoke-Captured $Exe $all
    if ($result.exit_code -ne 0) { return $null }
    $text = $result.output.Trim()
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    try { $envelope = $text | ConvertFrom-Json } catch { return $null }
    if ($envelope.PSObject.Properties.Name -contains 'data') { return $envelope.data }
    return $envelope
}

function Stop-DaemonBestEffort {
    param([string]$Exe)
    if ([string]::IsNullOrWhiteSpace($Exe) -or -not (Test-Path -LiteralPath $Exe -PathType Leaf)) { return }
    $all = @(Get-VcliPrefixArgs) + @('daemon', 'stop', '--json')
    $null = Invoke-Captured $Exe $all
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        $status = Get-DaemonData $Exe
        if ($null -eq $status -or -not [bool]$status.running) { return }
        Start-Sleep -Milliseconds 400
    }
    throw ("daemon did not stop within 20s: {0}" -f $Exe)
}

function Test-NoActiveJobs {
    param([string]$Exe)
    if ($SkipDaemon -or $Force) { return $true }
    $status = Get-DaemonData $Exe
    if ($null -eq $status -or -not [bool]$status.running) { return $true }
    $active = @($status.active_jobs).Count
    $collectors = @($status.collectors).Count
    if ($active -gt 0 -or $collectors -gt 0) {
        throw ("daemon has active jobs/collectors (active_jobs={0}, collectors={1}); wait for them to finish or pass -Force" -f $active, $collectors)
    }
    return $true
}

function Wait-DaemonHealth {
    param([string]$Exe, [int]$TimeoutSeconds)
    $deadline = (Get-Date).AddSeconds([Math]::Max(1, $TimeoutSeconds))
    $lastError = 'daemon not running yet'
    $lastStatus = $null
    do {
        $status = Get-DaemonData $Exe
        if ($null -ne $status -and [bool]$status.running) {
            $lastStatus = $status
            $hostName = [string]$status.host
            if ([string]::IsNullOrWhiteSpace($hostName) -or $hostName -eq '0.0.0.0' -or $hostName -eq '::') {
                $hostName = '127.0.0.1'
            }
            $url = ("http://{0}:{1}/v1/health" -f $hostName, $status.port)
            try {
                $health = Invoke-RestMethod -Uri $url -TimeoutSec 3 -ErrorAction Stop
                if ([bool]$health.ok -and [bool]$health.is_admin) {
                    return [ordered]@{
                        ok = $true
                        health_url = $url
                        status = $status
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
            } catch {
                $lastError = $_.Exception.Message
            }
        } else {
            $lastError = 'daemon not running'
        }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return [ordered]@{ ok = $false; error = $lastError; status = $lastStatus; health = $null }
}

function Start-DaemonAndWait {
    param([string]$Exe)
    if ($SkipDaemon) {
        return [ordered]@{ ok = $true; skipped = $true; reason = 'Skipped by -SkipDaemon' }
    }
    if (-not $SkipTask -and $null -ne (Get-TaskInfo)) {
        Set-TaskEnabled -Enabled $true
        Start-ScheduledTaskNow
        $health = Wait-DaemonHealth -Exe $Exe -TimeoutSeconds $HealthTimeoutSeconds
        if (-not $health.ok) {
            throw ("daemon health check failed: {0}" -f $health.error)
        }
        return $health
    }
    $all = @(Get-VcliPrefixArgs) + @('daemon', 'start', '--json')
    if ($DaemonPort -gt 0) { $all += @('--port', [string]$DaemonPort) }
    $result = Invoke-Captured $Exe $all
    if ($result.exit_code -ne 0) {
        throw ("daemon start failed (exit={0}): {1}" -f $result.exit_code, $result.output)
    }
    $health = Wait-DaemonHealth -Exe $Exe -TimeoutSeconds $HealthTimeoutSeconds
    if (-not $health.ok) {
        throw ("daemon health check failed: {0}" -f $health.error)
    }
    return $health
}

function Write-Journal {
    param($Journal)
    if ($null -eq $Journal) { return }
    $Journal.updated_at = (Get-Date).ToString('o')
    $tmp = $JournalPath + '.tmp-' + [guid]::NewGuid().ToString('N')
    ($Journal | ConvertTo-Json -Depth 16) | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $JournalPath -Force
}

function Read-Journal {
    if (-not (Test-Path -LiteralPath $JournalPath -PathType Leaf)) { return $null }
    try {
        $raw = Get-Content -LiteralPath $JournalPath -Raw -Encoding UTF8
        return ($raw | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function New-Journal {
    param([string]$Mode, [string]$FromRelease, [string]$ToRelease, [string]$Staging)
    $journal = [ordered]@{
        schema_version = 1
        mode = $Mode
        phase = 'prepared'
        root = $Root
        state_dir = $StateDir
        task_name = $TaskName
        from_release = $FromRelease
        to_release = $ToRelease
        staging = $Staging
        previous_junction = $PreviousJunction
        had_current = $false
        migration_source = $null
        flat_originals = $false
        previous_task_command = $null
        task_was_modified = $false
        state_backup = $null
        started_at = (Get-Date).ToString('o')
        updated_at = $null
        error = $null
    }
    return $journal
}

function Get-AnyVcliExe {
    param($Journal)
    if (Test-JunctionExists $CurrentPath) {
        $exe = Join-Path $CurrentPath 'vcli.exe'
        if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
    }
    if ($null -ne $Journal) {
        if (-not [string]::IsNullOrWhiteSpace([string]$Journal.to_release)) {
            $exe = Join-Path ([string]$Journal.to_release) 'vcli.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
        }
        if (-not [string]::IsNullOrWhiteSpace([string]$Journal.migration_source)) {
            $exe = Join-Path ([string]$Journal.migration_source) 'vcli.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
        }
    }
    if ($Layout -eq 'flat') {
        $exe = Join-Path $Root 'vcli.exe'
        if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
    }
    return $null
}

function Restore-TaskFromJournal {
    param($Journal)
    if ($SkipDaemon -or $SkipTask) { return }
    if (-not [bool]$Journal.task_was_modified) { return }
    $previous = [string]$Journal.previous_task_command
    if ([string]::IsNullOrWhiteSpace($previous)) {
        Remove-TaskIfExists
    } else {
        Install-Task -Command $previous
    }
}

function Test-Checksums {
    param([string]$PackageRoot)
    $sumsPath = Join-Path $PackageRoot 'SHA256SUMS'
    if (-not (Test-Path -LiteralPath $sumsPath -PathType Leaf)) {
        Add-Warning 'package has no SHA256SUMS; integrity verification skipped'
        return
    }
    $errors = New-Object System.Collections.ArrayList
    $verified = 0
    foreach ($line in (Get-Content -LiteralPath $sumsPath -Encoding UTF8)) {
        $m = [regex]::Match($line, '^([0-9a-fA-F]{64})\s{2}(.+)$')
        if (-not $m.Success) { continue }
        $expected = $m.Groups[1].Value.ToLowerInvariant()
        $relative = $m.Groups[2].Value
        $file = Join-Path $PackageRoot ($relative -replace '/', '\')
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            [void]$errors.Add(('missing: {0}' -f $relative))
            continue
        }
        $actual = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
        $verified++
        if ($actual -ne $expected) {
            [void]$errors.Add(('mismatch: {0}' -f $relative))
        }
    }
    if ($errors.Count -gt 0) {
        throw ("package checksum verification failed ({0} problems): {1}" -f $errors.Count, (@($errors) -join '; '))
    }
    Add-Action 'verify_checksums' ("verified {0} files from SHA256SUMS" -f $verified)
}

function Copy-ChildItems {
    param([string]$Source, [string]$Destination)
    $sourceFull = Get-FullPath $Source
    $reserved = @('releases', 'upgrade', 'current')
    foreach ($child in @(Get-ChildItem -LiteralPath $sourceFull -Force)) {
        if ((Test-SamePath $sourceFull $Root) -and ($reserved -contains $child.Name)) { continue }
        Copy-Item -LiteralPath $child.FullName -Destination $Destination -Recurse -Force
    }
}

function Stage-Package {
    param([string]$Staging)
    if (-not (Test-Path -LiteralPath $Staging -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $Staging | Out-Null
    }
    if (-not [string]::IsNullOrWhiteSpace($Zip)) {
        if (-not (Test-Path -LiteralPath $Zip -PathType Leaf)) { throw ("Zip not found: {0}" -f $Zip) }
        Expand-Archive -LiteralPath $Zip -DestinationPath $Staging -Force
    } else {
        $source = Get-FullPath $SourceDir
        if (-not (Test-Path -LiteralPath $source -PathType Container)) { throw ("SourceDir not found: {0}" -f $source) }
        Copy-ChildItems -Source $source -Destination $Staging
    }
    $hit = Get-ChildItem -LiteralPath $Staging -Filter 'vcli.exe' -Recurse -File | Select-Object -First 1
    if ($null -eq $hit) { throw 'staged package does not contain vcli.exe' }
    return $hit.DirectoryName
}

function New-ReleaseDir {
    param([string]$Version, [string]$StagingRoot)
    $base = if ([string]::IsNullOrWhiteSpace($Version)) { 'dev' } else { $Version }
    $label = ("{0}-{1}" -f $base, $Stamp)
    $dir = Join-Path $ReleasesDir $label
    $suffix = 1
    while (Test-Path -LiteralPath $dir) {
        $dir = Join-Path $ReleasesDir ("{0}-{1}-{2}" -f $base, $Stamp, $suffix)
        $suffix++
    }
    if (-not (Test-Path -LiteralPath $ReleasesDir -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $ReleasesDir | Out-Null
    }
    [IO.Directory]::Move($StagingRoot, $dir)
    return $dir
}

function Switch-Current {
    param($Journal)
    $hadCurrent = Test-JunctionExists $CurrentPath
    if ((Get-ItemSafe $CurrentPath) -ne $null -and -not $hadCurrent) {
        throw ("current exists but is not a junction: {0}; run -Migrate or fix the layout" -f $CurrentPath)
    }
    Remove-PathForcibly $NextJunction
    New-JunctionAt $NextJunction ([string]$Journal.to_release)
    $Journal.had_current = $hadCurrent
    $Journal.phase = 'switching'
    Write-Journal $Journal
    if ($hadCurrent) {
        Remove-PathForcibly $PreviousJunction
        [IO.Directory]::Move($CurrentPath, $PreviousJunction)
    }
    try {
        [IO.Directory]::Move($NextJunction, $CurrentPath)
    } catch {
        if ($hadCurrent -and -not (Test-JunctionExists $CurrentPath) -and (Test-JunctionExists $PreviousJunction)) {
            [IO.Directory]::Move($PreviousJunction, $CurrentPath)
        }
        throw
    }
    $Journal.phase = 'switched'
    Write-Journal $Journal
    Add-Action 'switch_current' ("current -> {0}" -f $Journal.to_release)
}

function Rollback-Journal {
    param($Journal)
    $exe = Get-AnyVcliExe $Journal
    if (-not $SkipDaemon) {
        try { Stop-DaemonBestEffort $exe } catch { Add-Warning ('rollback: daemon stop failed: ' + $_.Exception.Message) }
    }
    $previousExists = Test-JunctionExists $PreviousJunction
    $currentExists = Test-JunctionExists $CurrentPath
    if ($null -ne (Get-ItemSafe $CurrentPath) -and -not $currentExists) {
        throw ("current is not a junction; refusing automatic rollback: {0}" -f $CurrentPath)
    }
    if ($previousExists) {
        if ($currentExists) {
            Add-Action 'rollback_junction' 'removed the unverified new current junction'
            [IO.Directory]::Delete($CurrentPath)
            $currentExists = $false
        }
        [IO.Directory]::Move($PreviousJunction, $CurrentPath)
        Add-Action 'rollback_junction' 'restored previous current junction'
    } elseif ([bool]$Journal.had_current) {
        if (-not $currentExists) {
            if ((Get-ItemSafe $CurrentPath) -ne $null) {
                throw ("current is not a junction; refusing automatic rollback: {0}" -f $CurrentPath)
            }
            throw 'previous junction is missing and current was not modified; manual intervention required'
        }
        Add-Action 'rollback_junction' 'old current junction was never moved; left in place'
    } else {
        if ($currentExists) {
            [IO.Directory]::Delete($CurrentPath)
            Add-Action 'rollback_junction' 'removed new current junction (no previous release)'
        } elseif ((Get-ItemSafe $CurrentPath) -ne $null) {
            throw ("current is not a junction; refusing automatic rollback: {0}" -f $CurrentPath)
        } else {
            Add-Action 'rollback_junction' 'no junction to restore; empty/migration layout preserved'
        }
    }
    try { Restore-TaskFromJournal $Journal } catch { Add-Warning ('rollback: task restore failed: ' + $_.Exception.Message) }
    if (-not $SkipDaemon -and -not $SkipTask) {
        try { Set-TaskEnabled -Enabled $true } catch { Add-Warning ('rollback: task enable failed: ' + $_.Exception.Message) }
    }
    $Journal.phase = 'rolled_back'
    $Journal.error = 'rolled back after interruption/failure'
    Write-Journal $Journal
    $script:RolledBack = $true
    if (-not $SkipDaemon -and (Test-JunctionExists $CurrentPath)) {
        $restoredExe = Join-Path $CurrentPath 'vcli.exe'
        try { Stop-DaemonBestEffort $restoredExe } catch { Add-Warning ('rollback: could not stop the failed daemon: ' + $_.Exception.Message) }
        try {
            $health = Start-DaemonAndWait -Exe $restoredExe
            $script:Result.daemon = $health
            Add-Action 'rollback_health' ('restored daemon healthy: {0}' -f $health.health_url)
        } catch {
            Add-Warning ('rollback: restored daemon did not become healthy: ' + $_.Exception.Message)
        }
    }
}

function Invoke-Recovery {
    $journal = Read-Journal
    if ($null -eq $journal) { return $false }
    $phase = [string]$journal.phase
    if ($phase -eq 'committed' -or $phase -eq 'rolled_back') {
        Remove-Item -LiteralPath $JournalPath -Force -ErrorAction SilentlyContinue
        Remove-PathForcibly $NextJunction
        return $false
    }
    Add-Action 'recover' ("pending journal phase={0}; rolling back" -f $phase)
    if ($phase -ne 'prepared') {
        try {
            Rollback-Journal $journal
        } catch {
            $script:Manual = $true
            throw ("automatic recovery failed: {0}; inspect {1}" -f $_.Exception.Message, $JournalPath)
        }
    } else {
        $staging = [string]$journal.staging
        if (-not [string]::IsNullOrWhiteSpace($staging)) { Remove-PathForcibly $staging }
        Remove-PathForcibly $NextJunction
        $journal.phase = 'rolled_back'
        Write-Journal $journal
        $script:RolledBack = $true
        Add-Action 'recover' 'staging discarded; current layout untouched'
    }
    return $true
}

function Cleanup-Committed {
    param($Journal)
    Remove-JunctionAt $PreviousJunction
    $staging = [string]$Journal.staging
    if (-not [string]::IsNullOrWhiteSpace($staging)) { Remove-PathForcibly $staging }
    Get-ChildItem -LiteralPath $UpgradeDir -Directory -Filter 'staging-*' -ErrorAction SilentlyContinue |
        ForEach-Object { Remove-PathForcibly $_.FullName }
    # keep N releases, never delete the current target
    $currentTarget = Get-JunctionTarget $CurrentPath
    $releaseDirs = @(Get-ChildItem -LiteralPath $ReleasesDir -Directory -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending)
    $keep = [Math]::Max(1, $KeepReleases)
    $kept = 0
    foreach ($dir in $releaseDirs) {
        $full = Get-FullPath $dir.FullName
        if ($null -ne $currentTarget -and (Test-SamePath $full $currentTarget)) { continue }
        if ($kept -lt ($keep - 1)) {
            $kept++
            continue
        }
        Remove-PathForcibly $full
        Add-Action 'release_gc' ("removed old release {0}" -f $dir.Name)
    }
    if ([bool]$Journal.flat_originals -and (Test-SamePath ([string]$Journal.migration_source) $Root)) {
        $leftovers = Join-Path $UpgradeDir ("flat-leftovers-{0}" -f $Stamp)
        $reserved = @('releases', 'upgrade', 'current')
        $moved = 0
        foreach ($child in @(Get-ChildItem -LiteralPath $Root -Force)) {
            if ($reserved -contains $child.Name) { continue }
            if (-not (Test-Path -LiteralPath $leftovers -PathType Container)) {
                New-Item -ItemType Directory -Force -Path $leftovers | Out-Null
            }
            Move-Item -LiteralPath $child.FullName -Destination $leftovers -Force
            $moved++
        }
        if ($moved -gt 0) {
            Add-Action 'flatten_leftovers' ("moved {0} flat items to {1}" -f $moved, $leftovers)
        }
    }
}

function Invoke-StateBackup {
    if (-not $StateBackup) { return $null }
    if ([string]::IsNullOrWhiteSpace($StateDir) -or -not (Test-Path -LiteralPath $StateDir -PathType Container)) {
        Add-Warning ('state backup requested but StateDir does not exist: {0}' -f $StateDir)
        return $null
    }
    $backup = Join-Path $UpgradeDir ("state-backup-{0}.zip" -f $Stamp)
    $items = @(Get-ChildItem -LiteralPath $StateDir -Force | Select-Object -ExpandProperty FullName)
    if ($items.Count -eq 0) {
        Add-Warning ('state backup requested but StateDir is empty: {0}' -f $StateDir)
        return $null
    }
    try {
        Compress-Archive -Path $items -DestinationPath $backup -CompressionLevel Optimal
    } catch {
        throw ("state backup failed: {0}" -f $_.Exception.Message)
    }
    Add-Action 'state_backup' ("state directory archived to {0}" -f $backup)
    return $backup
}

# ---------------------------------------------------------------------------
# validation and layout
# ---------------------------------------------------------------------------

$Root = Get-FullPath $Root
if ($Apply -and $Preview) { throw '-Apply and -Preview are mutually exclusive; choose one.' }
if ($Recover -and ($Migrate -or -not [string]::IsNullOrWhiteSpace($Zip) -or -not [string]::IsNullOrWhiteSpace($SourceDir))) {
    throw '-Recover cannot be combined with -Migrate or package arguments.'
}
if ($Migrate -and (-not [string]::IsNullOrWhiteSpace($Zip) -or -not [string]::IsNullOrWhiteSpace($SourceDir))) {
    throw '-Migrate cannot be combined with -Zip/-SourceDir.'
}
if (-not [string]::IsNullOrWhiteSpace($Zip) -and -not [string]::IsNullOrWhiteSpace($SourceDir)) {
    throw '-Zip and -SourceDir are mutually exclusive.'
}
if ($KeepReleases -lt 1) { throw '-KeepReleases must be >= 1.' }
if ([string]::IsNullOrWhiteSpace($TaskName) -or $TaskName -match '["\r\n]') { throw 'TaskName is empty or unsafe.' }

$isApply = [bool]$Apply -or ([bool]$Recover -and -not [bool]$Preview)
if (-not $isApply -and -not $Preview -and -not $Recover) { $isApply = $false }

$ReleasesDir = Join-Path $Root 'releases'
$CurrentPath = Join-Path $Root 'current'
$UpgradeDir = Join-Path $Root 'upgrade'
$JournalPath = Join-Path $UpgradeDir 'journal.json'
$LockPath = Join-Path $UpgradeDir 'lock'
$PreviousJunction = Join-Path $UpgradeDir 'current.previous'
$NextJunction = Join-Path $UpgradeDir 'current.next'
$Stamp = Get-Date -Format 'yyyyMMdd_HHmmss'

$taskInfo = Get-TaskInfo
if ([string]::IsNullOrWhiteSpace($StateDir)) {
    if ($null -ne $taskInfo -and -not [string]::IsNullOrWhiteSpace($taskInfo.state_dir)) {
        $StateDir = $taskInfo.state_dir
    } else {
        $StateDir = Join-Path (Join-Path $env:LOCALAPPDATA 'vcli') 'state'
    }
}
if ([string]::IsNullOrWhiteSpace($BinDir) -and $null -ne $taskInfo -and -not [string]::IsNullOrWhiteSpace($taskInfo.bin_dir)) {
    $BinDir = $taskInfo.bin_dir
}
if ([string]::IsNullOrWhiteSpace($ProjectDir) -and $null -ne $taskInfo -and -not [string]::IsNullOrWhiteSpace($taskInfo.project_dir)) {
    $ProjectDir = $taskInfo.project_dir
}
if ($DaemonPort -eq 0 -and $null -ne $taskInfo -and -not [string]::IsNullOrWhiteSpace($taskInfo.port)) {
    if ($taskInfo.port -match '^\d+$') { $DaemonPort = [int]$taskInfo.port }
}
$StateDir = Get-FullPath $StateDir

if (Test-PathInside $StateDir $Root) {
    throw ("StateDir must not be inside the install Root (state={0}, root={1}); refusing to risk state data" -f $StateDir, $Root)
}

$Layout = 'missing'
if (Test-Path -LiteralPath $Root -PathType Container) {
    if (Test-JunctionExists $CurrentPath) {
        $Layout = 'versioned'
    } elseif (Test-Path -LiteralPath (Join-Path $Root 'vcli.exe') -PathType Leaf) {
        $Layout = 'flat'
    } elseif (Test-Path -LiteralPath $ReleasesDir -PathType Container) {
        $Layout = 'broken'
    } else {
        $Layout = 'unknown'
    }
}

$script:Result.root = $Root
$script:Result.state_dir = $StateDir
$script:Result.task_name = $TaskName
$script:Result.journal = $JournalPath

# ---------------------------------------------------------------------------
# preview
# ---------------------------------------------------------------------------

if (-not $isApply) {
    $script:Result.mode = if ($Recover) { 'recover-preview' } elseif ($Migrate) { 'migrate-preview' } else { 'preview' }
    $pending = Read-Journal
    $currentTarget = Get-JunctionTarget $CurrentPath
    $daemon = $null
    $probeExe = if ($Layout -eq 'versioned') { Join-Path $CurrentPath 'vcli.exe' } elseif ($Layout -eq 'flat') { Join-Path $Root 'vcli.exe' } else { $null }
    if ($probeExe -and (Test-Path -LiteralPath $probeExe -PathType Leaf)) { $daemon = Get-DaemonData $probeExe }
    $script:Result.daemon = if ($null -eq $daemon) { $null } else {
        [ordered]@{
            running = $daemon.running
            pid = $daemon.pid
            port = $daemon.port
            is_admin = $daemon.is_admin
            active_jobs = @($daemon.active_jobs).Count
            collectors = @($daemon.collectors).Count
        }
    }
    $plan = [ordered]@{
        layout = $Layout
        current_target = $currentTarget
        releases = @(Get-ChildItem -LiteralPath $ReleasesDir -Directory -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
        pending_journal = if ($null -eq $pending) { $null } else { [ordered]@{ phase = $pending.phase; mode = $pending.mode; to_release = $pending.to_release } }
        elevated = (Test-Admin)
        migrate = [bool]$Migrate
        source_root = $(if ($Migrate -and -not [string]::IsNullOrWhiteSpace($SourceRoot)) { Get-FullPath $SourceRoot } elseif ($Layout -eq 'flat') { $Root } else { $null })
        package = $(if (-not [string]::IsNullOrWhiteSpace($Zip)) { Get-FullPath $Zip } elseif (-not [string]::IsNullOrWhiteSpace($SourceDir)) { Get-FullPath $SourceDir } else { $null })
        task_command = $(if ($null -eq $taskInfo) { $null } else { $taskInfo.command_line })
    }
    if ($Layout -eq 'missing') { Add-Action 'preview' 'Root does not exist; -Apply with -Zip/-SourceDir will create releases/ + current' }
    if ($Layout -eq 'flat' -and -not $Migrate) { Add-Warning 'flat layout detected; run once with -Migrate (or -Migrate -SourceRoot <flat dir>)' }
    if ($null -ne $pending -and $pending.phase -notin @('committed', 'rolled_back')) {
        Add-Warning ('pending journal phase={0}; the next -Apply/-Recover will roll it back' -f $pending.phase)
    }
    $script:Result.plan = $plan
    Write-ResultAndExit -ExitCode 0
}

# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------

if (-not (Test-Admin)) {
    if (-not ($NoElevationCheck -and $SkipDaemon -and $SkipTask)) {
        throw 'Apply/Recover requires an elevated PowerShell session (Run as Administrator). -NoElevationCheck is only allowed together with -SkipDaemon -SkipTask for offline/sandbox tests.'
    }
    Add-Warning '-NoElevationCheck used with -SkipDaemon -SkipTask: daemon, scheduled task and health checks were not exercised.'
}

if (-not (Test-Path -LiteralPath $UpgradeDir -PathType Container)) {
    New-Item -ItemType Directory -Force -Path $UpgradeDir | Out-Null
}
try {
    $script:LockHandle = [IO.File]::Open($LockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch {
    $script:Manual = $true
    throw ("another upgrade is in progress (lock: {0}): {1}" -f $LockPath, $_.Exception.Message)
}

try {
    $recovered = Invoke-Recovery
    if ($Recover) {
        $script:Result.mode = 'recover'
        $script:Result.applied = $true
        $script:Result.rolled_back = $script:RolledBack
        $script:Result.from_release = $null
        $script:Result.to_release = $null
        Write-ResultAndExit -ExitCode 0
    }

    if ($Migrate) {
        $script:Result.mode = 'migrate'
        if ($Layout -eq 'versioned') { throw 'Root is already a versioned layout; use a normal upgrade instead of -Migrate.' }
        if ($Layout -eq 'unknown') { throw ('Root exists but is neither a flat vcli install nor a versioned layout: {0}' -f $Root) }
        if ($Layout -eq 'broken') { throw ('Root has releases/ but no current junction; inspect {0} or pass -Recover' -f $UpgradeDir) }

        $migrationSource = if (-not [string]::IsNullOrWhiteSpace($SourceRoot)) { Get-FullPath $SourceRoot } elseif ($Layout -eq 'flat') { $Root } else { $null }
        if ([string]::IsNullOrWhiteSpace($migrationSource)) {
            throw 'nothing to migrate: Root has no flat install; pass -SourceRoot <flat dir>.'
        }
        if (-not (Test-Path -LiteralPath (Join-Path $migrationSource 'vcli.exe') -PathType Leaf)) {
            throw ("migration source has no vcli.exe: {0}" -f $migrationSource)
        }
        if ($Layout -eq 'flat' -and -not (Test-SamePath $migrationSource $Root)) {
            throw 'Root is itself a flat install; SourceRoot must be empty or equal to Root.'
        }

        $staging = Join-Path $UpgradeDir ('staging-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path $staging | Out-Null
        Copy-ChildItems -Source $migrationSource -Destination $staging
        $pkgRoot = $staging
        if (-not (Test-Path -LiteralPath (Join-Path $pkgRoot 'vcli.exe') -PathType Leaf)) {
            throw 'migration staging does not contain vcli.exe'
        }
        $versionInfo = Get-VcliVersion (Join-Path $pkgRoot 'vcli.exe')
        if (-not [string]::IsNullOrWhiteSpace($ExpectedVersion) -and $versionInfo.version -ne $ExpectedVersion) {
            throw ("vcli version mismatch: expected {0}, got {1}" -f $ExpectedVersion, $versionInfo.version)
        }
        $script:Result.from_release = $migrationSource
        $script:Result.to_release = $null

        $journal = New-Journal -Mode 'migrate' -FromRelease $migrationSource -ToRelease '' -Staging $staging
        $journal.migration_source = $migrationSource
        $journal.flat_originals = (Test-SamePath $migrationSource $Root)
        $journal.previous_task_command = if ($null -eq $taskInfo) { $null } else { $taskInfo.command_line }
        Write-Journal $journal
        $script:JournalObject = $journal
        Add-Action 'migrate' ("flat source {0} -> releases/" -f $migrationSource)

        Test-NoActiveJobs (Join-Path $migrationSource 'vcli.exe') | Out-Null
        if (-not $SkipDaemon -and -not $SkipTask) { Set-TaskEnabled -Enabled $false }
        if (-not $SkipDaemon) { Stop-DaemonBestEffort (Join-Path $migrationSource 'vcli.exe') }

        $releaseDir = New-ReleaseDir -Version $versionInfo.version -StagingRoot $pkgRoot
        $journal.to_release = $releaseDir
        $journal.staging = $null
        $script:Result.to_release = $releaseDir
        Write-Journal $journal
        Add-Action 'release_ready' $releaseDir

        Switch-Current -Journal $journal

        $newExe = Join-Path $CurrentPath 'vcli.exe'
        if (-not $SkipDaemon -and -not $SkipTask) {
            $taskCommand = New-TaskCommand -Exe $newExe -Bin $BinDir -Project $ProjectDir -State $StateDir -Port $DaemonPort
            Install-Task -Command $taskCommand
            $journal.task_was_modified = $true
            $journal.previous_task_command = if ($null -eq $taskInfo) { $null } else { $taskInfo.command_line }
            Write-Journal $journal
            Set-TaskEnabled -Enabled $true
            Add-Action 'task_register' $taskCommand
        }
        $health = Start-DaemonAndWait -Exe $newExe
        $script:Result.daemon = $health

        $journal.phase = 'committed'
        Write-Journal $journal
        try { Cleanup-Committed -Journal $journal } catch { Add-Warning ('post-commit cleanup failed: ' + $_.Exception.Message) }
        Remove-Item -LiteralPath $JournalPath -Force -ErrorAction SilentlyContinue
        $script:Result.applied = $true
        $script:Result.ok = $true
        Write-ResultAndExit -ExitCode 0
    }

    if ([string]::IsNullOrWhiteSpace($Zip) -and [string]::IsNullOrWhiteSpace($SourceDir)) {
        throw 'nothing to do: pass -Zip/-SourceDir to upgrade, or -Migrate, or -Recover.'
    }
    if ($Layout -eq 'flat') {
        throw 'flat layout detected; run once with -Migrate (-SourceRoot <flat dir>) before upgrading.'
    }
    if ($Layout -notin @('versioned', 'missing')) {
        throw ('Root is not a usable install (layout={0}); pass -Migrate or use a new/empty Root with -Zip/-SourceDir.' -f $Layout)
    }
    $isFreshInstall = ($Layout -ne 'versioned')
    $script:Result.mode = if ($isFreshInstall) { 'install' } else { 'upgrade' }
    $fromTarget = $null
    if (-not $isFreshInstall) {
        $fromTarget = Get-JunctionTarget $CurrentPath
        if ($null -eq $fromTarget -or -not (Test-Path -LiteralPath $fromTarget -PathType Container)) {
            throw ('current junction is missing or dangling: {0}' -f $CurrentPath)
        }
    }
    $script:Result.from_release = $fromTarget

    $staging = Join-Path $UpgradeDir ('staging-' + [guid]::NewGuid().ToString('N'))
    $pkgRoot = Stage-Package -Staging $staging
    Test-Checksums -PackageRoot $pkgRoot
    $versionInfo = Get-VcliVersion (Join-Path $pkgRoot 'vcli.exe')
    if (-not [string]::IsNullOrWhiteSpace($ExpectedVersion) -and $versionInfo.version -ne $ExpectedVersion) {
        throw ("vcli version mismatch: expected {0}, got {1}" -f $ExpectedVersion, $versionInfo.version)
    }

    $currentExe = $null
    if (-not $isFreshInstall) {
        $currentExe = Join-Path $CurrentPath 'vcli.exe'
        Test-NoActiveJobs $currentExe | Out-Null
    } elseif ($null -ne $taskInfo -and (Test-Path -LiteralPath $taskInfo.command -PathType Leaf)) {
        Test-NoActiveJobs $taskInfo.command | Out-Null
    }

    $journal = New-Journal -Mode $(if ($isFreshInstall) { 'install' } else { 'upgrade' }) -FromRelease $fromTarget -ToRelease '' -Staging $staging
    $journal.previous_task_command = if ($null -eq $taskInfo) { $null } else { $taskInfo.command_line }
    Write-Journal $journal
    $script:JournalObject = $journal
    Add-Action 'stage' ("verified {0} ({1})" -f $versionInfo.text, $pkgRoot)

    if (-not $SkipDaemon -and -not $SkipTask) { Set-TaskEnabled -Enabled $false }
    if (-not $SkipDaemon) {
        $stopExe = $currentExe
        if ([string]::IsNullOrWhiteSpace($stopExe) -and $null -ne $taskInfo) { $stopExe = $taskInfo.command }
        if (-not [string]::IsNullOrWhiteSpace($stopExe)) { Stop-DaemonBestEffort $stopExe }
    }
    $backup = Invoke-StateBackup
    $script:Result.state_backup = $backup
    $journal.state_backup = $backup

    $releaseDir = New-ReleaseDir -Version $versionInfo.version -StagingRoot $pkgRoot
    $journal.to_release = $releaseDir
    $journal.staging = $null
    $script:Result.to_release = $releaseDir
    Write-Journal $journal
    Add-Action 'release_ready' $releaseDir

    Switch-Current -Journal $journal

    $newExe = Join-Path $CurrentPath 'vcli.exe'
    if (-not $SkipDaemon -and -not $SkipTask) {
        $needTask = ($null -eq (Get-TaskInfo)) -or ($taskInfo.command_line -notmatch [regex]::Escape($CurrentPath))
        if ($needTask) {
            $taskCommand = New-TaskCommand -Exe $newExe -Bin $BinDir -Project $ProjectDir -State $StateDir -Port $DaemonPort
            Install-Task -Command $taskCommand
            $journal.task_was_modified = $true
            Write-Journal $journal
            Add-Action 'task_register' $taskCommand
        }
        Set-TaskEnabled -Enabled $true
    }
    $health = Start-DaemonAndWait -Exe $newExe
    $script:Result.daemon = $health

    $journal.phase = 'committed'
    Write-Journal $journal
    try { Cleanup-Committed -Journal $journal } catch { Add-Warning ('post-commit cleanup failed: ' + $_.Exception.Message) }
    Remove-Item -LiteralPath $JournalPath -Force -ErrorAction SilentlyContinue
    $script:Result.applied = $true
    $script:Result.ok = $true
    Write-ResultAndExit -ExitCode 0
} catch {
    $message = $_.Exception.Message
    $script:Result.error = $message
    $journal = $script:JournalObject
    if ($null -ne $journal -and (Test-Path -LiteralPath $JournalPath -PathType Leaf)) {
        try {
            $disk = Read-Journal
            if ($null -ne $disk -and $disk.phase -in @('switching', 'switched')) {
                Rollback-Journal $disk
            } elseif ($null -ne $disk -and $disk.phase -eq 'prepared') {
                $staging = [string]$disk.staging
                if (-not [string]::IsNullOrWhiteSpace($staging)) { Remove-PathForcibly $staging }
                Remove-PathForcibly $NextJunction
                Remove-Item -LiteralPath $JournalPath -Force -ErrorAction SilentlyContinue
                Add-Action 'cleanup' 'discarded staged package; current layout untouched'
            }
        } catch {
            $script:Manual = $true
            $script:Result.error = ($message + ' | rollback failed: ' + $_.Exception.Message)
        }
    }
    $script:Result.rolled_back = $script:RolledBack
    $exit = if ($script:Manual) { 3 } elseif ($script:RolledBack) { 2 } else { 1 }
    Write-ResultAndExit -ExitCode $exit
} finally {
    if ($null -ne $script:LockHandle) {
        try { $script:LockHandle.Dispose() } catch { }
        $script:LockHandle = $null
    }
}
