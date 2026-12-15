param(
    [string]$Python = "python",
    [string]$OutputDir = "$PSScriptRoot\..\.state\vcli\dist"
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..").Path
$work = Join-Path $root ".state\vcli\build"
$spec = Join-Path $root ".state\vcli\spec"
New-Item -ItemType Directory -Force -Path $OutputDir, $work, $spec | Out-Null

# vision_cli/config.py resolves HARNESS_ROOT from the frozen module location;
# these data directories therefore land under PyInstaller's _MEIPASS root.
& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name vcli `
    --paths $root `
    --collect-submodules vision_cli.domains `
    --add-data "$root\skills;skills" `
    --add-data "$root\docs\cli;docs\cli" `
    --distpath $OutputDir `
    --workpath $work `
    --specpath $spec `
    (Join-Path $root "tools\vcli_entry.py")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}
Write-Host "Built: $(Join-Path $OutputDir 'vcli.exe')"
