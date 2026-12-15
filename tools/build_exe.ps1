<#
.SYNOPSIS
Build standalone vcli.exe using PyInstaller (onedir, onefile, or both).

.EXAMPLE
powershell -ExecutionPolicy Bypass -File tools\build_exe.ps1 -Mode onefile
powershell -ExecutionPolicy Bypass -File tools\build_exe.ps1 -Mode both
#>
param(
    [ValidateSet("onedir", "onefile", "both")]
    [string]$Mode = "onedir",
    [string]$DistRoot = "",
    [string]$WorkRoot = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $DistRoot) { $DistRoot = Join-Path $RepoRoot "dist" }
if (-not $WorkRoot) { $WorkRoot = Join-Path $RepoRoot ".state\pyinstaller_build" }

$SpecFile = Join-Path $RepoRoot "vcli.spec"
if (-not (Test-Path $SpecFile)) {
    throw "未找到 vcli.spec: $SpecFile"
}

$ModesToBuild = if ($Mode -eq "both") { @("onedir", "onefile") } else { @($Mode) }

foreach ($m in $ModesToBuild) {
    $env:VCLI_BUILD_MODE = $m
    $mWork = Join-Path $WorkRoot $m
    $mDist = if ($m -eq "onefile") { Join-Path $DistRoot "onefile" } else { $DistRoot }
    New-Item -ItemType Directory -Force -Path $mWork | Out-Null
    New-Item -ItemType Directory -Force -Path $mDist | Out-Null

    Write-Host "[build_exe] Building vcli ($m)..." -ForegroundColor Cyan
    & python -m PyInstaller --clean --noconfirm --workpath $mWork --distpath $mDist $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed for mode=$m (exit=$LASTEXITCODE)"
    }
}

Write-Host "[build_exe] Done. Outputs in: $DistRoot" -ForegroundColor Green
