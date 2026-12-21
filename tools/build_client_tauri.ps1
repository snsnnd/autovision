# Windows x64: Rust MSVC, VS C++ Build Tools, Node, Python + PyInstaller.
param([switch]$SkipFrontendBuild, [switch]$SkipBridgeBuild)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    if (-not $SkipFrontendBuild) {
        Push-Location client\web
        try {
            if (-not (Test-Path node_modules)) {
                npm.cmd ci --no-audit --no-fund
                if ($LASTEXITCODE) { throw "npm ci failed" }
            }
            npm.cmd run build
            if ($LASTEXITCODE) { throw "React build failed" }
        } finally { Pop-Location }
    }
    $Out = Join-Path $Root "dist\tauri-v7"
    $App = Join-Path $Out "vision-bridge"
    foreach ($dir in @($App, "$Out\vcli_onedir")) {
        if (Test-Path "$dir\.state") {
            throw "Runtime data found in $dir. Move the existing installation before rebuilding."
        }
    }
    if (-not $SkipBridgeBuild) {
        python -m PyInstaller --noconfirm --workpath .state\pyinstaller_build\sidecar `
            --specpath .state --distpath $Out --name vision-bridge --onedir --console `
            --paths . --collect-submodules vision_cli --exclude-module PySide6 `
            --exclude-module tkinter --exclude-module numpy `
            --add-data "$Root\client\dist;client\dist" --add-data "$Root\skills\vcli;skills\vcli" `
            --add-data "$Root\docs\cli;docs\cli" `
            --add-data "$Root\dist\mvp_bridge\mvp_bridge.exe;dist\mvp_bridge" `
            --add-data "$Root\scripts\upgrade_vcli.ps1;scripts" client\bridge_entry.py
        if ($LASTEXITCODE) { throw "Bridge build failed" }
        # PyInstaller may collect the build machine's SDK from the native bridge.
        $sdk = Join-Path $App "_internal\MVP_BaseLib.dll"
        if (Test-Path -LiteralPath $sdk) { Remove-Item -LiteralPath $sdk }
    }
    if (-not (Test-Path "$App\vision-bridge.exe")) { throw "Missing Python bridge" }
    $target = Join-Path $Root ".state\tauri-target"
    cargo build --release --locked --manifest-path client\src-tauri\Cargo.toml --target-dir $target
    if ($LASTEXITCODE) { throw "Tauri build failed" }
    Copy-Item "$target\release\vision-client.exe" $App -Force
    $bootstrap = New-Item -ItemType Directory -Force "$Out\bootstrap"
    Copy-Item tools\install_client.ps1,tools\ssh_bootstrap.ps1 $bootstrap.FullName -Force
    Copy-Item tools\ssh-bootstrap $bootstrap.FullName -Recurse -Force
    $parts = @($App, $bootstrap.FullName)
    if (Test-Path dist\vcli_onedir\vcli.exe) {
        $cli = New-Item -ItemType Directory -Force "$Out\vcli_onedir"
        Copy-Item dist\vcli_onedir\vcli.exe,dist\vcli_onedir\_internal $cli.FullName -Recurse -Force
        $parts += $cli.FullName
    }
    Compress-Archive -Path $parts -DestinationPath "$Out\AutoVision-Edge-V7-Tauri.zip" -Force
    Write-Host "Launch $App\vision-client.exe"
} finally { Pop-Location }
