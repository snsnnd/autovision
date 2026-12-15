<#
.SYNOPSIS
Build standalone VisionCLI Studio desktop client executable (dist\vision_client\vision-client.exe).

.EXAMPLE
powershell -ExecutionPolicy Bypass -File tools\build_client_exe.ps1
#>
param(
    [string]$DistRoot = "",
    [string]$WorkRoot = "",
    [switch]$SkipFrontendBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $DistRoot) { $DistRoot = Join-Path $RepoRoot "dist" }
if (-not $WorkRoot) { $WorkRoot = Join-Path $RepoRoot ".state\pyinstaller_build\client" }

if (-not $SkipFrontendBuild) {
    $WebDir = Join-Path $RepoRoot "client\web"
    Write-Host "[build_client_exe] Building frontend bundle..." -ForegroundColor Cyan
    Push-Location $WebDir
    try {
        & .\node_modules\.bin\tsc.CMD -b
        if ($LASTEXITCODE -ne 0) { throw "TypeScript build failed ($LASTEXITCODE)" }
        & .\node_modules\.bin\vite.CMD build
        if ($LASTEXITCODE -ne 0) { throw "Vite build failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

$SpecFile = Join-Path $RepoRoot "client.spec"
New-Item -ItemType Directory -Force -Path $WorkRoot | Out-Null
New-Item -ItemType Directory -Force -Path $DistRoot | Out-Null

Write-Host "[build_client_exe] Packaging vision-client.exe via PyInstaller..." -ForegroundColor Cyan
& python -m PyInstaller --clean --noconfirm --workpath $WorkRoot --distpath $DistRoot $SpecFile
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed ($LASTEXITCODE)"
}

Write-Host "[build_client_exe] Done. Output: $(Join-Path $DistRoot 'vision_client\vision-client.exe')" -ForegroundColor Green
