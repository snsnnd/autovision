[CmdletBinding()]
param(
    [string]$OutputDir = ""
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $OutputDir = Join-Path $Root ".state\packages"
}
$OutputDir = [IO.Path]::GetFullPath($OutputDir)
$PackageName = "vision_cli_with_skills_$Stamp"
$StageRoot = Join-Path $OutputDir $PackageName
$ZipPath = Join-Path $OutputDir "$PackageName.zip"

if (Test-Path $StageRoot) {
    Remove-Item -LiteralPath $StageRoot -Recurse -Force
}
if (Test-Path $ZipPath) {
    Remove-Item -LiteralPath $ZipPath -Force
}
New-Item -ItemType Directory -Path $StageRoot -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $StageRoot "src") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $StageRoot "docs") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $StageRoot "skills") -Force | Out-Null

Copy-Item -LiteralPath (Join-Path $Root "vision_cli") -Destination (Join-Path $StageRoot "src\vision_cli") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $Root "skills\vcli") -Destination (Join-Path $StageRoot "skills\vcli") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $Root "docs\cli") -Destination (Join-Path $StageRoot "docs\cli") -Recurse -Force

Get-ChildItem -LiteralPath $StageRoot -Directory -Recurse -Force | Where-Object { $_.Name -eq "__pycache__" } | Remove-Item -Recurse -Force
Get-ChildItem -LiteralPath $StageRoot -File -Recurse -Force | Where-Object { $_.Extension -eq ".pyc" } | Remove-Item -Force

Copy-Item -LiteralPath (Join-Path $Root "pyproject.toml") -Destination (Join-Path $StageRoot "pyproject.toml") -Force
Copy-Item -LiteralPath (Join-Path $Root "README.md") -Destination (Join-Path $StageRoot "README.md") -Force

$Launcher = @'
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$VcliArgs
)
$ErrorActionPreference = "Stop"
$env:PYTHONPATH = (Join-Path $PSScriptRoot "src") + [IO.Path]::PathSeparator + ($env:PYTHONPATH ?? "")
python -m vision_cli @VcliArgs
exit $LASTEXITCODE
'@
# PowerShell 5.1 has no ?? operator; keep the generated launcher compatible with it.
$Launcher = $Launcher.Replace('($env:PYTHONPATH ?? "")', '$(if ($env:PYTHONPATH) { $env:PYTHONPATH } else { "" })')
Set-Content -LiteralPath (Join-Path $StageRoot "vcli.ps1") -Value $Launcher -Encoding UTF8

$CmdLauncher = @'
@echo off
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
python -m vision_cli %*
exit /b %ERRORLEVEL%
'@
Set-Content -LiteralPath (Join-Path $StageRoot "vcli.cmd") -Value $CmdLauncher -Encoding ASCII

$Install = @'
# Vision CLI + vcli Skill bundle

## Requirements

- Windows PowerShell 5.1 or newer
- Python 3.11 or newer on PATH
- Python dependencies from `pyproject.toml` (`psutil`, `Pillow`)

Install dependencies from the bundle directory:

```powershell
python -m pip install psutil Pillow
```

## Run

```powershell
.\vcli.ps1 --version
.\vcli.ps1 doctor --json
.\vcli.cmd attr list --json
```

The Agent Skill is in `skills/vcli/SKILL.md` with detailed topics under `skills/vcli/topics/`.
The CLI contract documentation is in `docs/cli/`.
'@
Set-Content -LiteralPath (Join-Path $StageRoot "INSTALL.md") -Value $Install -Encoding UTF8

$AgentsMd = @'
# AGENTS.md — External Agent Quickstart for VisionCLI

1. First turn: run `python -m vision_cli onboard --lite --min-json` (or `--compact --json` on first setup) to inspect live host/daemon/buffer state, recent history, pinned memos, and starter recipes.
2. Read `skills/vcli/SKILL.md` and load only needed topics via `skill show <topic> --json`.
3. Never use `&&` in Windows PowerShell 5.1; use `; if ($LASTEXITCODE -eq 0) { ... }`. For JSON/script payloads, prefer stdin (`--spec -`, `--plan -`, `--from-stdin`, `attr cmd -`, `memo set --text -`).
4. Pass `--min-json` for compact single-line JSON (or `--json`). Once `daemon start --json` is running, commands auto-route in-process (`--local` to bypass). Offline writes preview by default and require `--apply`. Online `attr set` requires `--strict` (`--persist` writes back on `host stop`).
5. Prefer `project blueprint-apply`, `flow run` (with `retry`/`assert`/`on_error`), `script scaffold`/`bench`, `attr checkpoint`/`checkpoint-list`/`rollback`, `memo set`/`project brief`/`share`, `history list`/`stats`, `state status`/`gc`, and `collect start` + `buffer collage`/`replay`.
'@
Set-Content -LiteralPath (Join-Path $StageRoot "AGENTS.md") -Value $AgentsMd -Encoding UTF8

$Files = Get-ChildItem -LiteralPath $StageRoot -File -Recurse | Where-Object { $_.Name -ne "manifest.json" } | Sort-Object FullName
$ManifestFiles = @(
    foreach ($File in $Files) {
        $Relative = $File.FullName.Substring($StageRoot.Length).TrimStart('\', '/') -replace '\\', '/'
        [ordered]@{
            path = $Relative
            bytes = $File.Length
            sha256 = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        }
    }
)
$Manifest = [ordered]@{
    schema_version = 1
    package = "vision_cli_with_skills"
    created_at = (Get-Date).ToString("o")
    source_root = $Root
    python = ">=3.11"
    entrypoint = "vcli.ps1"
    skill_root = "skills/vcli/SKILL.md"
    files = $ManifestFiles
}
$Manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $StageRoot "manifest.json") -Encoding UTF8

Compress-Archive -Path (Join-Path $StageRoot "*") -DestinationPath $ZipPath -CompressionLevel Optimal
Write-Output "PACKAGE_DIR=$StageRoot"
Write-Output "PACKAGE_ZIP=$ZipPath"
Write-Output "FILE_COUNT=$($ManifestFiles.Count)"
Write-Output "ZIP_BYTES=$((Get-Item -LiteralPath $ZipPath).Length)"
