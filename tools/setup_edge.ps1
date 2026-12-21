#Requires -Version 5.1
# V7 runs in place. Only dependency installation needs elevation.
param([switch]$Apply, [switch]$InstallSshServer, [switch]$OptionalSsh, [switch]$Worker, [switch]$CheckOnly, [switch]$VerifyOnly)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$assets = Join-Path $PSScriptRoot 'offline_assets'
$client = Join-Path $root 'vision-bridge\vision-client.exe'
$vc = 'vc_redist.x64.exe'
$web = 'MicrosoftEdgeWebView2RuntimeInstallerX64.exe'
$ssh = 'OpenSSH-Win64.msi'
$hashes = @{
    $vc  = 'cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b'
    $web = '4fe15948ee6fc75d71cc12c45cb2ec22bc3e61c48ed524c0d2657aa36823e094'
    $ssh = '788d8643464a01eb63640a2fd746f9ed23d106b5a901a35f88dc8cd40e446ac9'
}
function Test-Vc {
    $v = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64' -ErrorAction SilentlyContinue
    return ($v.Installed -eq 1 -and [version]($v.Version -replace '^v','') -ge [version]'14.44.35211.0')
}
function Test-Web {
    $key = 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    $pv = (Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue).pv
    return ($pv -and $pv -ne '0.0.0.0')
}
function Test-Ssh {
    $svc = Get-Service sshd -ErrorAction SilentlyContinue
    return ($svc.Status -eq 'Running' -and $svc.StartType -eq 'Automatic')
}
function Install-Dependency($file, $options) {
    $exe = Join-Path $assets $file
    if ($file -eq $ssh) {
        $options = "/i `"$exe`" /qn /norestart ADDLOCAL=Server /L*v `"$env:TEMP\AutoVision-sshd.log`""
        $exe = "$env:SystemRoot\System32\msiexec.exe"
    }
    Write-Host "Installing $file ..."
    $code = (Start-Process -FilePath $exe -ArgumentList $options -Wait -PassThru).ExitCode
    if ($code -eq 3010) { Write-Warning 'Restart Windows and rerun setup.'; exit 3010 }
    if ($code -ne 0) { throw "$file failed: $code" }
}
if (-not [Environment]::Is64BitProcess) { throw 'Use Windows x64 PowerShell.' }
foreach ($file in $client,"$root\vision-bridge\vision-bridge.exe","$root\vcli_onedir\vcli.exe") {
    if (!$Worker -and !$CheckOnly -and !$VerifyOnly -and !(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Extract the entire ZIP first: $file missing" }
}
$needVc = !(Test-Vc)
$needWeb = !(Test-Web)
$sshInstalled = [bool](Get-Service sshd -ErrorAction SilentlyContinue)
$needSsh = $InstallSshServer -and !(Test-Ssh)
Write-Host "Required: VC++=$needVc WebView2=$needWeb SSH setup=$needSsh Installed=$sshInstalled Optional=$OptionalSsh"
if ($CheckOnly) {
    if ($needVc -or $needWeb) { exit 10 }
    if (!$OptionalSsh) {
        if ($needSsh) { exit 10 }
        exit 0
    }
    # Optional SSH: only ask the installer to run when sshd is not installed.
    # If a broken/stopped sshd exists already, do not reinstall or block launch.
    if ($InstallSshServer -and !$sshInstalled) { exit 11 }
    exit 0
}
foreach ($name in $hashes.Keys) {
    if ($name -eq $ssh -and !$InstallSshServer) { continue }
    if ((Get-FileHash -LiteralPath (Join-Path $assets $name)).Hash -ne $hashes[$name]) {
        throw "Offline installer checksum mismatch: $name"
    }
}
if ($VerifyOnly) { Write-Host 'Offline files verified.'; exit 0 }
if (!$Apply) { Write-Host 'Preview only. Offline files verified.'; exit 0 }
if (!$Worker) {
    if ($needVc -or $needWeb -or $needSsh) {
        $options = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Apply -Worker"
        if ($InstallSshServer) { $options += ' -InstallSshServer' }
        if ($OptionalSsh) { $options += ' -OptionalSsh' }
        $child = Start-Process "$PSHOME\powershell.exe" -Verb RunAs -ArgumentList $options -PassThru -Wait
        if ($child.ExitCode -eq 3010) { Write-Warning 'Restart Windows and rerun setup.'; exit 3010 }
        if ($child.ExitCode) { throw 'Setup failed. See %ProgramData%\AutoVision-Setup.log' }
    }
    Start-Process -FilePath $client -WorkingDirectory (Split-Path $client)
    exit 0
}
Start-Transcript -Path "$env:ProgramData\AutoVision-Setup.log" -Append
try {
    if ($needVc) { Install-Dependency $vc '/install /quiet /norestart' }
    if (!(Test-Vc)) { throw 'VC++ x64 verification failed' }
    if ($needWeb) { Install-Dependency $web '/silent /install' }
    if (!(Test-Web)) { throw 'WebView2 verification failed' }
    if ($needSsh) {
        try {
            if (!(Get-Service sshd -ErrorAction SilentlyContinue)) {
                if (Get-NetTCPConnection -State Listen -LocalPort 22 -ErrorAction SilentlyContinue) {
                    throw 'TCP 22 already in use'
                }
                Install-Dependency $ssh
                # Restrict the new MSI rule to local maintenance on the LAN.
                $rule = Get-NetFirewallRule -DisplayName 'OpenSSH SSH Server Preview (sshd)'
                $rule | Set-NetFirewallRule -RemoteAddress LocalSubnet -Profile Any
            }
            Set-Service sshd -StartupType Automatic
            Start-Service sshd
            if (!(Test-Ssh)) { throw 'sshd service verification failed' }
        } catch {
            if ($OptionalSsh) {
                Write-Warning ("OpenSSH optional setup skipped: " + $_.Exception.Message)
            } else {
                throw
            }
        }
    }
    Write-Host 'Dependency setup complete.'
} finally {
    Stop-Transcript
}
