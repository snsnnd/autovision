#Requires -Version 5.1
<#
.SYNOPSIS
Build split AutoVision Edge release artifacts:
  - AutoVisionEdge.exe                  stable small runtime launcher
  - AutoVisionEdge-runtime-<ver>.zip    versioned runtime update package (no offline deps)
  - AutoVision-Edge-Setup.exe           offline installer (runtime + VC++/WebView2/OpenSSH)
  - latest.json / SHA256SUMS            update channel metadata
#>
param(
    [Parameter(Mandatory = $true)][string]$ClientDir,
    [Parameter(Mandatory = $true)][string]$Version,
    [string]$OutDir = "",
    [string]$OfflineAssetsDir = "",
    [string]$Channel = "stable",
    [string]$Notes = "",
    [switch]$SkipInstaller,
    [switch]$SkipSetupPreflight
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ($Version -notmatch '^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$') { throw "Invalid -Version: $Version" }
$ClientDir = (Resolve-Path -LiteralPath $ClientDir).Path
if (!$OutDir) { $OutDir = Join-Path $RepoRoot "dist\edge\$Version" }
$OutDir = [IO.Path]::GetFullPath($OutDir)
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
if (!$OfflineAssetsDir) { $OfflineAssetsDir = Join-Path $PSScriptRoot "offline_assets" }
$csc = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

foreach ($rel in "vision-bridge\vision-client.exe", "vision-bridge\vision-bridge.exe", "vcli_onedir\vcli.exe",
                 "bootstrap\ssh-bootstrap\bootstrap-windows.ps1") {
    if (!(Test-Path -LiteralPath (Join-Path $ClientDir $rel) -PathType Leaf)) {
        throw "ClientDir is missing $rel"
    }
}
if (!(Test-Path -LiteralPath $csc -PathType Leaf)) { throw "csc.exe not found: $csc" }

$stageRoot = Join-Path $OutDir (".stage-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $stageRoot | Out-Null
try {
    # 1. Stable launcher (no runtime/dependency payload)
    $launcher = Join-Path $OutDir "AutoVisionEdge.exe"
    & $csc /nologo /target:winexe /platform:x64 /codepage:65001 `
        /reference:System.Windows.Forms.dll /reference:System.Core.dll `
        "/out:$launcher" (Join-Path $PSScriptRoot "EdgeRuntimeLauncher.cs")
    if ($LASTEXITCODE) { throw "Stable launcher compilation failed" }

    # 1b. Standalone uninstaller (also embedded in Setup and copied to install root)
    $uninstaller = Join-Path $OutDir "Uninstall.exe"
    & $csc /nologo /target:winexe /platform:x64 /codepage:65001 `
        /reference:System.Windows.Forms.dll /reference:System.Core.dll `
        "/win32icon:$(Join-Path $RepoRoot 'client\src-tauri\icons\icon.ico')" `
        "/out:$uninstaller" (Join-Path $PSScriptRoot "EdgeUninstaller.cs")
    if ($LASTEXITCODE) { throw "Uninstaller compilation failed" }
    $uninstallerInfo = [ordered]@{
        filename = [IO.Path]::GetFileName($uninstaller)
        size = (Get-Item -LiteralPath $uninstaller).Length
        sha256 = (Get-FileHash -LiteralPath $uninstaller -Algorithm SHA256).Hash.ToLowerInvariant()
    }

    # 2. Runtime-only package (no bootstrap/offline assets)
    $runtimeStage = Join-Path $stageRoot "runtime"
    New-Item -ItemType Directory -Force -Path $runtimeStage | Out-Null
    foreach ($name in "vision-bridge", "vcli_onedir", "bootstrap") {
        Copy-Item -LiteralPath (Join-Path $ClientDir $name) -Destination (Join-Path $runtimeStage $name) -Recurse -Force
    }
    # Bootstrap scripts are needed at runtime for SSH CA trust/status; the
    # large offline dependency installers stay installer-only.
    foreach ($excluded in "bootstrap\offline_assets", "bootstrap\offline_assets.zip") {
        $excludedPath = Join-Path $runtimeStage $excluded
        if (Test-Path -LiteralPath $excludedPath) { Remove-Item -LiteralPath $excludedPath -Recurse -Force }
    }
    $sdk = Join-Path $runtimeStage "vision-bridge\_internal\MVP_BaseLib.dll"
    if (Test-Path -LiteralPath $sdk) { Remove-Item -LiteralPath $sdk -Force }
    $runtimeMeta = [ordered]@{
        schema = 1
        version = $Version
        built_at = (Get-Date).ToUniversalTime().ToString("o")
        entry = "vision-bridge/vision-client.exe"
        components = @("vision-bridge", "vcli_onedir", "bootstrap")
    } | ConvertTo-Json -Depth 4
    [IO.File]::WriteAllText((Join-Path $runtimeStage "runtime.json"), $runtimeMeta, (New-Object Text.UTF8Encoding($false)))

    $runtimeZip = Join-Path $OutDir "AutoVisionEdge-runtime-$Version.zip"
    if (Test-Path -LiteralPath $runtimeZip) { Remove-Item -LiteralPath $runtimeZip -Force }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::CreateFromDirectory(
        $runtimeStage, $runtimeZip, [IO.Compression.CompressionLevel]::Optimal, $false
    )
    $runtimeHash = (Get-FileHash -LiteralPath $runtimeZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $runtimeSize = (Get-Item -LiteralPath $runtimeZip).Length
    Write-Host "[build_edge_release] runtime: $runtimeZip ($runtimeSize bytes, sha256=$runtimeHash)"

    $installerInfo = $null
    if (!$SkipInstaller) {
        $runtimeRes = Join-Path $stageRoot "runtime.zip"
        Copy-Item -LiteralPath $runtimeZip -Destination $runtimeRes -Force
        $versionFile = Join-Path $stageRoot "version.txt"
        [IO.File]::WriteAllText($versionFile, $Version, (New-Object Text.UTF8Encoding($false)))
        $resources = @(
            "/resource:$runtimeRes,runtime.zip",
            "/resource:$(Join-Path $PSScriptRoot 'setup_edge.ps1'),setup_edge.ps1",
            "/resource:$launcher,AutoVisionEdge.exe",
            "/resource:$uninstaller,Uninstall.exe",
            "/resource:$versionFile,version.txt"
        )
        if (!(Test-Path -LiteralPath $OfflineAssetsDir -PathType Container)) {
            throw "OfflineAssetsDir not found: $OfflineAssetsDir"
        }
        foreach ($name in "vc_redist.x64.exe", "MicrosoftEdgeWebView2RuntimeInstallerX64.exe", "OpenSSH-Win64.msi") {
            $asset = Join-Path $OfflineAssetsDir $name
            if (!(Test-Path -LiteralPath $asset -PathType Leaf)) { throw "Missing offline asset: $asset" }
            $resources += "/resource:$asset,$name"
        }
        if (!$SkipSetupPreflight) {
            $preflight = Join-Path $stageRoot "preflight\bootstrap\offline_assets"
            New-Item -ItemType Directory -Force -Path $preflight | Out-Null
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot "setup_edge.ps1") -Destination (Join-Path $stageRoot "preflight\bootstrap\setup_edge.ps1") -Force
            foreach ($name in "vc_redist.x64.exe", "MicrosoftEdgeWebView2RuntimeInstallerX64.exe", "OpenSSH-Win64.msi") {
                Copy-Item -LiteralPath (Join-Path $OfflineAssetsDir $name) -Destination (Join-Path $preflight $name) -Force
            }
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $stageRoot "preflight\bootstrap\setup_edge.ps1") -VerifyOnly -InstallSshServer
            if ($LASTEXITCODE) { throw "Offline setup preflight failed ($LASTEXITCODE)" }
        }
        $installer = Join-Path $OutDir "AutoVision-Edge-Setup.exe"
        & $csc /nologo /target:winexe /platform:x64 /codepage:65001 `
            /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll `
            /reference:System.Windows.Forms.dll /reference:System.Core.dll `
            "/win32icon:$(Join-Path $RepoRoot 'client\src-tauri\icons\icon.ico')" `
            "/out:$installer" @resources (Join-Path $PSScriptRoot "EdgeLauncher.cs")
        if ($LASTEXITCODE) { throw "Installer compilation failed" }
        $installerInfo = [ordered]@{
            filename = [IO.Path]::GetFileName($installer)
            size = (Get-Item -LiteralPath $installer).Length
            sha256 = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
        }
        Write-Host "[build_edge_release] installer: $installer ($($installerInfo.size) bytes)"
    } else {
        $installer = $null
    }

    # 3. Update channel manifest and checksums (manifest itself is not self-hashed)
    $manifest = [ordered]@{
        schema = 1
        channel = $Channel
        version = $Version
        built_at = (Get-Date).ToUniversalTime().ToString("o")
        runtime = [ordered]@{
            filename = [IO.Path]::GetFileName($runtimeZip)
            size = $runtimeSize
            sha256 = $runtimeHash
        }
        min_bootstrap = 1
        notes = $Notes
        uninstaller = $uninstallerInfo
    }
    if ($installerInfo) { $manifest.installer = $installerInfo }
    $manifestPath = Join-Path $OutDir "latest.json"
    [IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding($false)))
    $sums = @()
    foreach ($f in @($launcher, $uninstaller, $runtimeZip) + @($installer | Where-Object { $_ })) {
        $sums += ((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant() + "  " + [IO.Path]::GetFileName($f))
    }
    [IO.File]::WriteAllText((Join-Path $OutDir "SHA256SUMS"), ($sums -join "`n") + "`n", (New-Object Text.UTF8Encoding($false)))
    Write-Host "[build_edge_release] manifest: $manifestPath"
    Write-Host "[build_edge_release] done"
} finally {
    if (Test-Path -LiteralPath $stageRoot) { Remove-Item -LiteralPath $stageRoot -Recurse -Force }
}
