<#
.SYNOPSIS
Build standalone AutoVision Server desktop executable (dist\autovision_server\autovision-server.exe).
#>
param(
    [string]$DistRoot = "",
    [string]$WorkRoot = "",
    [switch]$SkipFrontendBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $DistRoot) { $DistRoot = Join-Path $RepoRoot "dist" }
if (-not $WorkRoot) { $WorkRoot = Join-Path $RepoRoot ".state\pyinstaller_build\server" }

if (-not $SkipFrontendBuild) {
    $WebDir = Join-Path $RepoRoot "server\web"
    Write-Host "[build_server_exe] Building Server frontend bundle..." -ForegroundColor Cyan
    Push-Location $WebDir
    try {
        & npm run build
        if ($LASTEXITCODE -ne 0) { throw "Server frontend build failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

$SpecFile = Join-Path $RepoRoot "server.spec"
New-Item -ItemType Directory -Force -Path $WorkRoot | Out-Null
New-Item -ItemType Directory -Force -Path $DistRoot | Out-Null

Write-Host "[build_server_exe] Packaging autovision-server.exe via PyInstaller..." -ForegroundColor Cyan
& python -m PyInstaller --clean --noconfirm --workpath $WorkRoot --distpath $DistRoot $SpecFile
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed ($LASTEXITCODE)"
}

Write-Host "[build_server_exe] Done. Output: $(Join-Path $DistRoot 'autovision_server\autovision-server.exe')" -ForegroundColor Green
