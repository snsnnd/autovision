#Requires -Version 5.1
<#
.SYNOPSIS
Trust the Hub SSH CA on a Windows OpenSSH server and verify certificate login.

.DESCRIPTION
This script configures the in-box Windows OpenSSH Server to accept short-lived
user certificates issued by the Hub SSH CA.

It performs these changes:
  * optionally installs OpenSSH.Server via Add-WindowsCapability;
  * backs up C:\ProgramData\ssh\sshd_config to sshd_config.bak.<timestamp>;
  * prepends one idempotent, marker-delimited managed block to sshd_config;
  * writes the CA public key to C:\ProgramData\ssh\hub_ca.pub;
  * writes the accepted principal to C:\ProgramData\ssh\hub_principals;
  * restricts the managed files to SYSTEM and Administrators;
  * validates with "sshd -T" and restores the backup if validation fails;
  * restarts the sshd service.

The managed block is placed at the beginning of sshd_config. OpenSSH uses the
first value obtained for most global options, and a match block would make
these security settings conditional. Use -DryRun to preview all changes.

.PARAMETER CaPublicKey
Hub CA public key content (for example "ssh-ed25519 AAAA... comment") or the
path to a public key file.

.PARAMETER Principal
Accepted certificate principal. Defaults to "vision". It is written as one
line to the authorized principals file.

.PARAMETER Port
SSH listening port. Defaults to 22.

.PARAMETER BindAddress
Optional ListenAddress value (for example a Tailscale or management-network
IP). If omitted, no ListenAddress directive is added.

.PARAMETER DryRun
Print the planned file contents and commands without changing anything.

.PARAMETER Install
Install OpenSSH.Server with Add-WindowsCapability when it is not present.
Without this switch the script fails instead of installing software.

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bootstrap-windows.ps1 `
  -CaPublicKey C:\temp\hub_ca.pub -Principal vision -DryRun

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\bootstrap-windows.ps1 `
  -CaPublicKey C:\temp\hub_ca.pub -Principal vision -BindAddress 100.64.0.10 -Install

.NOTES
Requires an elevated PowerShell session. This script does not open firewall
ports. See README.md in this directory for verification, rollback, and security
guidance.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$CaPublicKey,

    [ValidateNotNullOrEmpty()]
    [string]$Principal = 'vision',

    [ValidateRange(1, 65535)]
    [int]$Port = 22,

    [string]$BindAddress = '',

    [switch]$DryRun,

    [switch]$Install
)

$ErrorActionPreference = 'Stop'

$OpenSshCapabilityName = 'OpenSSH.Server~~~~0.0.1.0'
$BeginMarker = '# BEGIN HUB SSH CA MANAGED BLOCK'
$EndMarker = '# END HUB SSH CA MANAGED BLOCK'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Assert-Administrator {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $windowsPrincipal = New-Object System.Security.Principal.WindowsPrincipal -ArgumentList $identity
    if (-not $windowsPrincipal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'This script must run from an elevated PowerShell session (Run as Administrator).'
    }
}

function Get-SshdBinaryPath {
    # An MSI install can register the service before this process sees a new PATH.
    $service = Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd' -ErrorAction SilentlyContinue
    if ($service.ImagePath -match '^"?([^"]+?\\sshd\.exe)"?(?:\s|$)') {
        $installed = [Environment]::ExpandEnvironmentVariables($Matches[1])
        if (Test-Path -LiteralPath $installed -PathType Leaf) { return $installed }
    }
    $candidate = Join-Path $env:SystemRoot 'System32\OpenSSH\sshd.exe'
    if (Test-Path -LiteralPath $candidate -PathType Leaf -ErrorAction SilentlyContinue) {
        return $candidate
    }

    $command = Get-Command sshd.exe -ErrorAction SilentlyContinue
    if ($null -ne $command) {
        return $command.Source
    }

    return $null
}

function Get-OpenSshCapabilityState {
    if ($null -eq (Get-Command Get-WindowsCapability -ErrorAction SilentlyContinue)) {
        return $null
    }

    try {
        $capability = Get-WindowsCapability -Online -Name $OpenSshCapabilityName -ErrorAction Stop
        if ($null -ne $capability) {
            return [string]$capability.State
        }
    } catch {
        Write-Verbose ("Get-WindowsCapability failed: {0}" -f $_.Exception.Message)
    }

    return $null
}

function Read-CaPublicKeyText {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Value
    )

    $trimmed = $Value.Trim()
    if ([string]::IsNullOrWhiteSpace($trimmed)) {
        throw 'CaPublicKey is empty.'
    }

    $isFile = $false
    if ($trimmed -notmatch '[\r\n]') {
        try {
            $isFile = Test-Path -LiteralPath $trimmed -PathType Leaf -ErrorAction Stop
        } catch {
            $isFile = $false
        }
    }

    if ($isFile) {
        $raw = [System.IO.File]::ReadAllText($trimmed)
    } elseif ($trimmed -match '^(ssh-|ecdsa-sha2-|sk-)') {
        $raw = $Value
    } else {
        throw ("CaPublicKey is neither an existing file nor a public key line: {0}" -f $Value)
    }

    $keyLines = New-Object System.Collections.Generic.List[string]
    foreach ($line in ($raw -split "\r?\n")) {
        $candidate = $line.Trim()
        if ($candidate -eq '' -or $candidate.StartsWith('#')) {
            continue
        }

        $parts = @($candidate -split '\s+', 3)
        if ($parts.Count -lt 2) {
            throw ("Invalid CA public key line: {0}" -f $candidate)
        }

        $keyType = $parts[0]
        if ($keyType -match '-cert-v01@openssh\.com$') {
            throw 'CaPublicKey must be a CA public key, not an OpenSSH certificate.'
        }
        if ($keyType -notmatch '^(ssh-|ecdsa-sha2-|sk-)') {
            throw ("Unsupported CA public key type: {0}" -f $keyType)
        }

        try {
            [void][Convert]::FromBase64String($parts[1])
        } catch {
            throw ("CA public key has invalid base64 data: {0}" -f $candidate)
        }

        [void]$keyLines.Add($candidate)
    }

    if ($keyLines.Count -eq 0) {
        throw 'CaPublicKey does not contain a usable public key.'
    }

    return ($keyLines.ToArray() -join "`r`n")
}

function ConvertTo-SshdConfigPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    return $Path.Replace('\', '/')
}

function Get-ManagedBlockLines {
    param(
        [Parameter(Mandatory = $true)]
        [string]$TrustedCaPath,

        [Parameter(Mandatory = $true)]
        [string]$PrincipalsPath,

        [Parameter(Mandatory = $true)]
        [int]$ListenPort,

        [string]$ListenAddress = ''
    )

    $lines = New-Object System.Collections.Generic.List[string]
    [void]$lines.Add($BeginMarker)
    [void]$lines.Add('PubkeyAuthentication yes')
    [void]$lines.Add('PasswordAuthentication no')
    [void]$lines.Add(("TrustedUserCAKeys {0}" -f $TrustedCaPath))
    [void]$lines.Add(("AuthorizedPrincipalsFile {0}" -f $PrincipalsPath))
    [void]$lines.Add(("Port {0}" -f $ListenPort))
    if (-not [string]::IsNullOrWhiteSpace($ListenAddress)) {
        [void]$lines.Add(("ListenAddress {0}" -f $ListenAddress))
    }
    [void]$lines.Add($EndMarker)

    return $lines.ToArray()
}

function Update-SshdConfigLines {
    param(
        [AllowEmptyCollection()]
        [string[]]$Lines,

        [Parameter(Mandatory = $true)]
        [string[]]$BlockLines
    )

    $cleanLines = New-Object System.Collections.Generic.List[string]
    $insideManagedBlock = $false

    foreach ($line in @($Lines)) {
        $trimmed = $line.Trim()

        if ($trimmed -eq $BeginMarker) {
            if ($insideManagedBlock) {
                throw 'sshd_config contains nested Hub SSH CA managed block markers. Refusing to edit it.'
            }
            $insideManagedBlock = $true
            continue
        }

        if ($trimmed -eq $EndMarker) {
            if (-not $insideManagedBlock) {
                throw 'sshd_config contains an unmatched Hub SSH CA end marker. Refusing to edit it.'
            }
            $insideManagedBlock = $false
            continue
        }

        if (-not $insideManagedBlock) {
            [void]$cleanLines.Add($line)
        }
    }

    if ($insideManagedBlock) {
        throw 'sshd_config contains an unterminated Hub SSH CA managed block. Refusing to edit it.'
    }

    $result = New-Object System.Collections.Generic.List[string]
    foreach ($blockLine in $BlockLines) {
        [void]$result.Add($blockLine)
    }

    if ($cleanLines.Count -gt 0) {
        if ($cleanLines[0].Trim() -ne '') {
            [void]$result.Add('')
        }
        foreach ($line in $cleanLines) {
            [void]$result.Add($line)
        }
    }

    return $result.ToArray()
}

function Set-RestrictedSshAcl {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    # Remove inherited ACEs. The resulting DACL contains only SYSTEM (read) and
    # the local Administrators group (full control, needed for idempotent updates).
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)

    $systemSid = New-Object System.Security.Principal.SecurityIdentifier -ArgumentList 'S-1-5-18'
    $administratorsSid = New-Object System.Security.Principal.SecurityIdentifier -ArgumentList 'S-1-5-32-544'
    $accessType = [System.Security.AccessControl.AccessControlType]::Allow
    $inheritance = [System.Security.AccessControl.InheritanceFlags]::None
    $propagation = [System.Security.AccessControl.PropagationFlags]::None

    $systemRule = New-Object System.Security.AccessControl.FileSystemAccessRule -ArgumentList @(
        $systemSid,
        [System.Security.AccessControl.FileSystemRights]::Read,
        $inheritance,
        $propagation,
        $accessType
    )
    $administratorsRule = New-Object System.Security.AccessControl.FileSystemAccessRule -ArgumentList @(
        $administratorsSid,
        [System.Security.AccessControl.FileSystemRights]::FullControl,
        $inheritance,
        $propagation,
        $accessType
    )

    [void]$acl.AddAccessRule($systemRule)
    [void]$acl.AddAccessRule($administratorsRule)
    Set-Acl -LiteralPath $Path -AclObject $acl -ErrorAction Stop
}

function Write-TextFileNoBom {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,

        [Parameter(Mandatory = $true)]
        [string]$Content
    )

    [System.IO.File]::WriteAllText($Path, $Content, $Utf8NoBom)
}

function Invoke-SshdConfigTest {
    param(
        [Parameter(Mandatory = $true)]
        [string]$SshdPath,

        [Parameter(Mandatory = $true)]
        [string]$ConfigPath
    )

    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $SshdPath
    $startInfo.Arguments = "-T -f `"$ConfigPath`""
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true

    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    $exitCode = -1

    try {
        [void]$process.Start()
        $stdout = $process.StandardOutput.ReadToEnd()
        $stderr = $process.StandardError.ReadToEnd()
        [void]$process.WaitForExit()
        $exitCode = $process.ExitCode
    } finally {
        try {
            if (-not $process.HasExited) {
                $process.Kill()
            }
        } catch { }
        $process.Dispose()
    }

    return [pscustomobject]@{
        ExitCode = $exitCode
        StdOut = $stdout
        StdErr = $stderr
    }
}

function Restart-SshdService {
    $service = Get-Service -Name sshd -ErrorAction Stop

    if ($service.Status -eq 'Running') {
        Restart-Service sshd -Force -ErrorAction Stop
    } else {
        Start-Service sshd -ErrorAction Stop
    }

    $deadline = (Get-Date).AddSeconds(20)
    do {
        $service.Refresh()
        if ($service.Status -eq 'Running') {
            break
        }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)

    if ($service.Status -ne 'Running') {
        throw 'The sshd service did not reach the Running state after restart.'
    }
}

function Get-VerificationHost {
    param(
        [string]$ListenAddress = ''
    )

    $address = ''
    if (-not [string]::IsNullOrWhiteSpace($ListenAddress)) {
        $address = $ListenAddress.Trim()
    }

    if ($address -eq '' -or @('0.0.0.0', '::', '*') -contains $address) {
        try {
            $address = [System.Net.Dns]::GetHostName()
        } catch {
            $address = $env:COMPUTERNAME
        }
    }

    if ([string]::IsNullOrWhiteSpace($address)) {
        $address = 'localhost'
    }

    $address = $address.TrimStart('[').TrimEnd(']')
    if ($address.Contains(':') -and -not ($address.StartsWith('[') -and $address.EndsWith(']'))) {
        $address = "[$address]"
    }

    return $address
}

function Show-VerificationCommands {
    param(
        [Parameter(Mandatory = $true)]
        [string]$CertificatePrincipal,

        [Parameter(Mandatory = $true)]
        [int]$ListenPort,

        [string]$ListenAddress = ''
    )

    $hostName = Get-VerificationHost -ListenAddress $ListenAddress
    $portOption = ''
    if ($ListenPort -ne 22) {
        $portOption = " -p $ListenPort"
    }

    Write-Host ''
    Write-Host 'Client verification (replace key/cert with the actual short-lived files):' -ForegroundColor Cyan
    Write-Host ("  ssh -i key -o CertificateFile=cert{0} {1}@{2}" -f $portOption, $CertificatePrincipal, $hostName)
    Write-Host '  ssh-keygen -L -f cert'
    Write-Host ''
    Write-Host 'The certificate should be valid, list the expected principal, and show the Hub CA as its signer.' -ForegroundColor DarkGray
}

try {
    if (-not $DryRun) { Assert-Administrator }

    $principalName = $Principal.Trim()
    if ([string]::IsNullOrWhiteSpace($principalName)) {
        throw 'Principal is empty.'
    }
    if ($principalName -match '[\s#]') {
        throw 'Principal must not contain whitespace or "#".'
    }

    $listenAddress = ''
    if (-not [string]::IsNullOrWhiteSpace($BindAddress)) {
        $listenAddress = $BindAddress.Trim()
        if ($listenAddress -match '[\s#]') {
            throw 'BindAddress must be a single address or host name without whitespace or "#".'
        }
    }

    $caKeyText = Read-CaPublicKeyText -Value $CaPublicKey

    $programData = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::CommonApplicationData)
    if ([string]::IsNullOrWhiteSpace($programData)) {
        $programData = $env:ProgramData
    }
    if ([string]::IsNullOrWhiteSpace($programData)) {
        throw 'Unable to determine the ProgramData directory.'
    }

    $sshDirectory = Join-Path $programData 'ssh'
    $configPath = Join-Path $sshDirectory 'sshd_config'
    $caKeyPath = Join-Path $sshDirectory 'hub_ca.pub'
    $principalsPath = Join-Path $sshDirectory 'hub_principals'
    $caConfigPath = ConvertTo-SshdConfigPath -Path $caKeyPath
    $principalsConfigPath = ConvertTo-SshdConfigPath -Path $principalsPath

    $blockLines = Get-ManagedBlockLines `
        -TrustedCaPath $caConfigPath `
        -PrincipalsPath $principalsConfigPath `
        -ListenPort $Port `
        -ListenAddress $listenAddress

    $configExists = Test-Path -LiteralPath $configPath -PathType Leaf -ErrorAction SilentlyContinue
    $originalLines = @()
    if ($configExists) {
        $originalLines = [System.IO.File]::ReadAllLines($configPath)
    }
    $newConfigLines = Update-SshdConfigLines -Lines $originalLines -BlockLines $blockLines

    $sshdPath = Get-SshdBinaryPath
    $sshdService = Get-Service -Name sshd -ErrorAction SilentlyContinue
    $serverInstalled = (($null -ne $sshdPath) -and ($null -ne $sshdService))
    $capabilityState = if (-not $serverInstalled) { Get-OpenSshCapabilityState }
    $capabilityInstalled = ($capabilityState -eq 'Installed')
    $needsInstall = -not ($serverInstalled -or $capabilityInstalled)

    if ($needsInstall -and -not $Install) {
        throw 'OpenSSH.Server is not installed. Re-run with -Install to install it, or install it first.'
    }

    $timestamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backupPath = ("{0}.bak.{1}" -f $configPath, $timestamp)
    $backupSuffix = 1
    while (Test-Path -LiteralPath $backupPath -ErrorAction SilentlyContinue) {
        $backupPath = ("{0}.bak.{1}-{2}" -f $configPath, $timestamp, $backupSuffix)
        $backupSuffix++
    }

    if ($DryRun) {
        Write-Host '[dry-run] No files, ACLs, services, or Windows capabilities will be changed.' -ForegroundColor Yellow
        Write-Host ''
        if ($needsInstall) {
            Write-Host ("Would install Windows capability: {0}" -f $OpenSshCapabilityName)
        }
        Write-Host ("Backup that would be created: {0}" -f $backupPath)
        Write-Host ("CA key file: {0}" -f $caKeyPath)
        Write-Host 'CA key ACL: inheritance disabled; SYSTEM read, Administrators full control only.'
        Write-Host 'CA key content:'
        foreach ($line in ($caKeyText -split "\r?\n")) {
            Write-Host ("  {0}" -f $line)
        }
        Write-Host ("Principals file: {0}" -f $principalsPath)
        Write-Host ("Principal content: {0}" -f $principalName)
        Write-Host ''
        Write-Host ("Managed block that would be prepended to {0}:" -f $configPath)
        foreach ($line in $blockLines) {
            Write-Host ("  {0}" -f $line)
        }
        Write-Host ''
        if ($null -ne $sshdPath) {
            Write-Host ("Would validate: {0} -T -f `"{1}`"" -f $sshdPath, $configPath)
        } else {
            Write-Host 'Would validate with sshd -T after installation.'
        }
        Write-Host 'Would restart: Restart-Service sshd'
        Show-VerificationCommands -CertificatePrincipal $principalName -ListenPort $Port -ListenAddress $listenAddress
        return
    }

    if ($needsInstall) {
        Write-Host ("Installing Windows capability {0} ..." -f $OpenSshCapabilityName) -ForegroundColor Cyan
        $installResult = Add-WindowsCapability -Online -Name $OpenSshCapabilityName -ErrorAction Stop
        if ($null -ne $installResult -and $installResult.RestartNeeded) {
            Write-Warning 'Windows reports that a restart is required to finish the OpenSSH.Server installation.'
        }

        $sshdPath = Get-SshdBinaryPath
        $sshdService = Get-Service -Name sshd -ErrorAction SilentlyContinue
        if ($null -eq $sshdPath -or $null -eq $sshdService) {
            throw 'OpenSSH.Server installation did not produce sshd.exe and the sshd service. Repair or reinstall OpenSSH.Server.'
        }
    }

    if ($null -eq $sshdPath -or $null -eq $sshdService) {
        throw 'OpenSSH.Server is incomplete: sshd.exe or the sshd service is missing. Repair or reinstall OpenSSH.Server.'
    }

    if (-not $configExists) {
        if ($Install) {
            # A fresh capability install may create sshd_config and host keys only
            # after the service has started once. Starting it here is an explicit
            # consequence of -Install; the service is hardened and restarted below.
            Write-Host 'sshd_config is not present yet; starting sshd once to initialize it ...' -ForegroundColor Cyan
            $sshdService = Get-Service -Name sshd -ErrorAction Stop
            if ($sshdService.Status -ne 'Running') {
                Start-Service -Name sshd -ErrorAction Stop
            }

            $deadline = (Get-Date).AddSeconds(30)
            while (-not (Test-Path -LiteralPath $configPath -PathType Leaf -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) {
                Start-Sleep -Milliseconds 500
                $sshdService.Refresh()
            }

            $configExists = Test-Path -LiteralPath $configPath -PathType Leaf -ErrorAction SilentlyContinue
            if (-not $configExists) {
                throw ("sshd_config was not created at {0}. Start the sshd service once, then re-run this script." -f $configPath)
            }

            $originalLines = [System.IO.File]::ReadAllLines($configPath)
            $newConfigLines = Update-SshdConfigLines -Lines $originalLines -BlockLines $blockLines
        } else {
            throw ("sshd_config was not found at {0}. Start the sshd service once or install OpenSSH.Server, then re-run this script." -f $configPath)
        }
    }

    if (-not (Test-Path -LiteralPath $sshDirectory -PathType Container -ErrorAction SilentlyContinue)) {
        [void](New-Item -ItemType Directory -Path $sshDirectory -Force -ErrorAction Stop)
    }

    $backupCreated = $false
    try {
        Copy-Item -LiteralPath $configPath -Destination $backupPath -Force -ErrorAction Stop
        $backupCreated = $true
        Write-Host ("Backed up sshd_config to {0}" -f $backupPath) -ForegroundColor DarkGray

        Write-TextFileNoBom -Path $caKeyPath -Content ($caKeyText + "`r`n")
        Set-RestrictedSshAcl -Path $caKeyPath
        Write-Host ("Wrote CA public key to {0} and restricted its ACL." -f $caKeyPath)

        Write-TextFileNoBom -Path $principalsPath -Content ($principalName + "`r`n")
        Set-RestrictedSshAcl -Path $principalsPath
        Write-Host ("Wrote accepted principal to {0}." -f $principalsPath)

        $configText = ($newConfigLines -join "`r`n") + "`r`n"
        Write-TextFileNoBom -Path $configPath -Content $configText
        Write-Host ("Updated managed block in {0}" -f $configPath)

        $testResult = Invoke-SshdConfigTest -SshdPath $sshdPath -ConfigPath $configPath
        if ($null -eq $testResult) {
            throw 'sshd -T did not return a result.'
        }
        if ($testResult.ExitCode -ne 0) {
            $details = (($testResult.StdErr, $testResult.StdOut) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }) -join "`r`n"
            if ($details.Length -gt 4000) {
                $details = $details.Substring(0, 4000) + '...'
            }
            throw ("sshd -T rejected the generated configuration (exit {0}).`r`n{1}" -f $testResult.ExitCode, $details.Trim())
        }
        Write-Host 'sshd -T validation passed.' -ForegroundColor Green
    } catch {
        $failure = $_
        if ($backupCreated) {
            try {
                Copy-Item -LiteralPath $backupPath -Destination $configPath -Force -ErrorAction Stop
                Write-Warning ("Change failed; restored sshd_config from {0}" -f $backupPath)
            } catch {
                Write-Warning ("Change failed and automatic restore also failed. Restore manually from {0}: {1}" -f $backupPath, $_.Exception.Message)
            }
        }
        throw $failure.Exception
    }

    Restart-SshdService
    Write-Host 'sshd restarted with certificate authentication enabled.' -ForegroundColor Green
    Write-Host ("CA key:         {0}" -f $caKeyPath)
    Write-Host ("Principals:     {0}" -f $principalsPath)
    Write-Host ("Config backup:  {0}" -f $backupPath)
    Show-VerificationCommands -CertificatePrincipal $principalName -ListenPort $Port -ListenAddress $listenAddress
} catch {
    Write-Host ("[ssh-bootstrap] ERROR: {0}" -f $_.Exception.Message) -ForegroundColor Red
    exit 1
}
