param(
    [string]$Python = "python",
    [string]$OutputDir = "$PSScriptRoot\..\.state\perf_report_viewer\dist"
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..").Path
$work = Join-Path $root ".state\perf_report_viewer\build"
$spec = Join-Path $root ".state\perf_report_viewer\spec"
New-Item -ItemType Directory -Force -Path $OutputDir, $work, $spec | Out-Null

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name PerfReportViewer `
    --paths $root `
    --distpath $OutputDir `
    --workpath $work `
    --specpath $spec `
    (Join-Path $root "tools\perf_report_viewer.py")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}
Write-Host "Built: $(Join-Path $OutputDir 'PerfReportViewer.exe')"
