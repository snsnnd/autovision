param(
    [string]$Python = "python",
    [string]$OutputDir = "$PSScriptRoot\..\.state\mask_perf_monitor\dist"
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..").Path
$work = Join-Path $root ".state\mask_perf_monitor\build"
$spec = Join-Path $root ".state\mask_perf_monitor\spec"
New-Item -ItemType Directory -Force -Path $OutputDir, $work, $spec | Out-Null

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name MaskPerfMonitor `
    --paths $root `
    --collect-submodules vision_cli.domains `
    --distpath $OutputDir `
    --workpath $work `
    --specpath $spec `
    (Join-Path $root "tools\mask_perf_monitor.py")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}
Write-Host "Built: $(Join-Path $OutputDir 'MaskPerfMonitor.exe')"
