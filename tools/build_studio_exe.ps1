$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Push-Location (Join-Path $Root "studio\web")
try {
    if (-not (Test-Path "node_modules")) {
        & npm.cmd ci --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { throw "npm ci failed ($LASTEXITCODE)" }
    }
    & npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw "Studio frontend build failed ($LASTEXITCODE)" }
} finally {
    Pop-Location
}

Push-Location $Root
try {
    & python -m PyInstaller --noconfirm --clean --workpath .state\pyinstaller_build\studio studio.spec
    if ($LASTEXITCODE -ne 0) { throw "Studio packaging failed ($LASTEXITCODE)" }
} finally {
    Pop-Location
}
