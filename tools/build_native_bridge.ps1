<#
.SYNOPSIS
Build standalone native mvp_bridge.exe against MVP_BaseLib.dll using Visual Studio x64 toolchain.
#>
param(
    [string]$MvpSourceRoot = "D:\vision_work\bin_win64\VisionCLI\MVP_MutiOS2.5界面源码(1)",
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutDir) { $OutDir = Join-Path $RepoRoot "dist\mvp_bridge" }

$Src = Join-Path $PSScriptRoot "native_bridge\mvp_bridge.cpp"
$ObjDir = Join-Path $RepoRoot ".state\native_bridge_build"
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
New-Item -ItemType Directory -Force -Path $ObjDir | Out-Null

$VsWhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $VsWhere)) { throw "未找到 vswhere.exe，请安装 Visual Studio / Build Tools" }
$VsPath = & $VsWhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $VsPath) { throw "未找到带 VC x64 工具链的 Visual Studio 安装" }
$VcVars = Join-Path $VsPath "VC\Auxiliary\Build\vcvars64.bat"

$IncDir = Join-Path $MvpSourceRoot "inc"
$LibDir = Join-Path $MvpSourceRoot "lib\x64\release"
$ExeOut = Join-Path $OutDir "mvp_bridge.exe"
$ObjOut = Join-Path $ObjDir "mvp_bridge.obj"

$Cmd = "@call `"$VcVars`" >nul && cl.exe /nologo /std:c++17 /EHsc /MD /O2 /utf-8 /wd4828 /D `"`_CRT_SECURE_NO_WARNINGS`" /I `"$IncDir`" `"$Src`" /Fo`"$ObjOut`" /link /SUBSYSTEM:CONSOLE /LIBPATH:`"$LibDir`" MVP_BaseLib.lib ws2_32.lib shell32.lib /OUT:`"$ExeOut`""
cmd.exe /c $Cmd
if ($LASTEXITCODE -ne 0) {
    throw "cl.exe build failed with exit=$LASTEXITCODE"
}

Write-Host "[build_native_bridge] Built cleanly: $ExeOut" -ForegroundColor Green
