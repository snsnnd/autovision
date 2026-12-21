<#
.SYNOPSIS
Build a self-contained Zero-Touch Provisioning bundle for clean Windows IPCs:
  dist\AutoVision-Edge-Bundle\
    vision_client\          (standalone PyInstaller executable + offline React dist)
    vcli_onedir\            (required installer source from dist\vcli_onedir)
    bootstrap\              (install_client.ps1, ssh_bootstrap.ps1, ssh-bootstrap\, offline_assets\)
    OneClickSetup.bat       (double-click UAC elevated bootstrapper)
  dist\AutoVision-Edge-Bundle.zip

.PARAMETER SkipClientBuild
Skip rebuilding vision-client.exe if dist\vision_client already exists.

.PARAMETER OfflineAssetsDir
Optional folder containing offline installers (e.g. OpenSSH-Win64-*.msi, vc_redist.x64.exe).
Defaults to tools\offline_assets.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File tools\build_ipc_bundle.ps1
#>
param(
    [string]$DistRoot = "",
    [string]$OfflineAssetsDir = "",
    [switch]$SkipClientBuild,
    [string]$V7Zip,
    [switch]$SingleExe
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $DistRoot) { $DistRoot = Join-Path $RepoRoot "dist" }
if (-not $OfflineAssetsDir) { $OfflineAssetsDir = Join-Path $PSScriptRoot "offline_assets" }

if ($SingleExe -and !$V7Zip) { throw '-SingleExe requires -V7Zip' }
if ($V7Zip) {
    # Use the packaged client, never a live directory containing credentials.
    $stage = Join-Path $DistRoot ("stage-" + [guid]::NewGuid().ToString("N"))
    $output = Join-Path $DistRoot 'AutoVision-Edge-V7-Offline.zip'
    try {
        Expand-Archive -LiteralPath $V7Zip -DestinationPath $stage
        if ($SingleExe -and (Test-Path "$stage\bootstrap\offline_assets")) { throw 'Use a client-only V7 ZIP' }
        $assets = New-Item -ItemType Directory -Path "$stage\bootstrap\offline_assets"
        foreach ($name in 'vc_redist.x64.exe','MicrosoftEdgeWebView2RuntimeInstallerX64.exe','OpenSSH-Win64.msi') {
            Copy-Item -LiteralPath (Join-Path $OfflineAssetsDir $name) -Destination $assets.FullName
        }
        Copy-Item "$PSScriptRoot\setup_edge.ps1" "$stage\bootstrap"
        foreach ($mode in 'Setup','Setup-With-SSH') {
            $option = if ($mode -eq 'Setup-With-SSH') { '-InstallSshServer' } else { '' }
            @('@echo off',
              ('powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap\setup_edge.ps1" -Apply ' + $option),
              'if errorlevel 1 (','  pause','  exit /b 1',')') |
                Set-Content "$stage\$mode.bat" -Encoding Ascii
        }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$stage\bootstrap\setup_edge.ps1" -InstallSshServer
        if ($LASTEXITCODE) { throw 'Offline preflight failed' }
        if ($SingleExe) {
            $exe = Join-Path $DistRoot 'AutoVision-Edge-SSH.exe'
            $launcher = Join-Path $stage 'AutoVisionEdge.exe'
            $versionFile = Join-Path $stage 'version.txt'
            $version = '8.0.0-legacy-' + (Get-Date -Format 'yyyyMMddHHmmss')
            [IO.File]::WriteAllText($versionFile, $version, (New-Object Text.UTF8Encoding($false)))
            & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /platform:x64 /codepage:65001 `
                /reference:System.Windows.Forms.dll /reference:System.Core.dll `
                "/out:$launcher" "$PSScriptRoot\EdgeRuntimeLauncher.cs"
            if ($LASTEXITCODE) { throw 'Stable launcher compilation failed' }
            $resources = @("/resource:$V7Zip,runtime.zip", "/resource:$PSScriptRoot\setup_edge.ps1,setup_edge.ps1",
                           "/resource:$launcher,AutoVisionEdge.exe", "/resource:$versionFile,version.txt")
            foreach ($file in Get-ChildItem $assets.FullName -File) {
                $resources += "/resource:$($file.FullName),$($file.Name)"
            }
            & "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /platform:x64 /codepage:65001 `
                /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll `
                /reference:System.Windows.Forms.dll /reference:System.Core.dll `
                "/win32icon:$RepoRoot\client\src-tauri\icons\icon.ico" "/out:$exe" @resources "$PSScriptRoot\EdgeLauncher.cs"
            if ($LASTEXITCODE) { throw 'Single EXE compilation failed' }
            Get-FileHash $exe
            return
        }
        Compress-Archive -Path "$stage\*" -DestinationPath $output -CompressionLevel Fastest -Force
        Get-FileHash $output
    } finally {
        if (Test-Path $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    }
    return
}

$ClientOutDir = Join-Path $DistRoot "vision_client"
$CliDir = Join-Path $DistRoot "vcli_onedir"
if (!(Test-Path "$CliDir\vcli.exe" -PathType Leaf) -or !(Test-Path "$CliDir\_internal" -PathType Container)) {
    throw "Build the vcli onedir package in $CliDir first."
}
if (-not $SkipClientBuild) {
    Write-Host "[build_ipc_bundle] Step 1/3: Building standalone vision-client.exe..." -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot "build_client_exe.ps1") -DistRoot $DistRoot
    if ($LASTEXITCODE -ne 0) { throw "build_client_exe.ps1 failed ($LASTEXITCODE)" }
}
if (-not (Test-Path (Join-Path $ClientOutDir "vision-client.exe"))) {
    throw "Missing vision-client.exe in $ClientOutDir"
}

$BundleDir = Join-Path $DistRoot "AutoVision-Edge-Bundle"
if (Test-Path $BundleDir) { Remove-Item -Recurse -Force $BundleDir }
New-Item -ItemType Directory -Force -Path $BundleDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BundleDir "bootstrap") | Out-Null

Write-Host "[build_ipc_bundle] Step 2/3: Copying client executable and bootstrap scripts..." -ForegroundColor Cyan
Copy-Item -Recurse -Force $ClientOutDir (Join-Path $BundleDir "vision_client")
$CliBundle = New-Item -ItemType Directory -Path (Join-Path $BundleDir "vcli_onedir")
Copy-Item "$CliDir\vcli.exe" $CliBundle.FullName
Copy-Item -Recurse "$CliDir\_internal" $CliBundle.FullName
Copy-Item -Force (Join-Path $PSScriptRoot "install_client.ps1") (Join-Path $BundleDir "bootstrap\install_client.ps1")
Copy-Item -Force (Join-Path $PSScriptRoot "ssh_bootstrap.ps1") (Join-Path $BundleDir "bootstrap\ssh_bootstrap.ps1")
if (Test-Path (Join-Path $PSScriptRoot "ssh-bootstrap")) {
    Copy-Item -Recurse -Force (Join-Path $PSScriptRoot "ssh-bootstrap") (Join-Path $BundleDir "bootstrap\ssh-bootstrap")
}

# Include optional offline installers (OpenSSH-Win64-*.msi / vc_redist.x64.exe) if present
$BundleOfflineDir = Join-Path $BundleDir "bootstrap\offline_assets"
New-Item -ItemType Directory -Force -Path $BundleOfflineDir | Out-Null
if (Test-Path $OfflineAssetsDir) {
    Copy-Item -Recurse -Force (Join-Path $OfflineAssetsDir "*") $BundleOfflineDir -ErrorAction SilentlyContinue
}

# Create double-click elevated installer entry (OneClickSetup.bat)
$SetupBat = @"
@echo off
chcp 65001 >nul
title AutoVision Edge 工控机一键装机初始化

:: Request UAC administrator elevation if not elevated
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [AutoVision] 正在请求管理员权限以完成环境初始化...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

set "ROOT=%~dp0"
echo ============================================================
echo   AutoVision Edge 工控机一键环境初始化
echo ============================================================
echo.
echo [1] 标准内网模式：安装 OpenSSH Server + 防火墙 + 开机自启 Daemon
echo [2] 纯单机断网模式：跳过 OpenSSH，仅部署客户端与本机 Daemon
echo.
set /p MODE=请选择模式 [1/2，默认 1]:
if "%MODE%"=="" set "MODE=1"

:: If offline VC++ redistributable is bundled, install silently first
if exist "%ROOT%bootstrap\offline_assets\vc_redist.x64.exe" (
    echo [AutoVision] 检测到离线 VC++ 运行库，正在静默安装...
    "%ROOT%bootstrap\offline_assets\vc_redist.x64.exe" /install /quiet /norestart
)

:: If Mode 1 and offline OpenSSH MSI is bundled, install it before running ssh_bootstrap
if "%MODE%"=="1" (
    for %%F in ("%ROOT%bootstrap\offline_assets\OpenSSH-Win64*.msi") do (
        echo [AutoVision] 检测到离线 OpenSSH 安装包 %%~nxF，正在安装...
        msiexec /i "%%~fF" /qn /norestart ADDLOCAL=Client,Server
    )
    powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%bootstrap\install_client.ps1" -Apply -SourceDir "%ROOT%vcli_onedir" -TargetDir "C:\AutoVisionEdge" -InstallSshServer
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%bootstrap\install_client.ps1" -Apply -SourceDir "%ROOT%vcli_onedir" -TargetDir "C:\AutoVisionEdge" -SkipSshBootstrap
)
if errorlevel 1 exit /b 1

echo.
echo [AutoVision] 初始化流程结束，正在启动 AutoVision Edge 产线终端...
start "" "%ROOT%vision_client\vision-client.exe"
pause
"@
Set-Content -Path (Join-Path $BundleDir "OneClickSetup.bat") -Value $SetupBat -Encoding UTF8

Write-Host "[build_ipc_bundle] Step 3/3: Compressing AutoVision-Edge-Bundle.zip..." -ForegroundColor Cyan
$ZipPath = Join-Path $DistRoot "AutoVision-Edge-Bundle.zip"
if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
Compress-Archive -Path (Join-Path $BundleDir "*") -DestinationPath $ZipPath -CompressionLevel Optimal

Write-Host "[build_ipc_bundle] Done! Deliverable: $ZipPath" -ForegroundColor Green
