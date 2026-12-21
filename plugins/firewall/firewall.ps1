$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch {}
function Emit($obj) { $obj | ConvertTo-Json -Depth 10 -Compress | Write-Output }
try {
  $raw = [Console]::In.ReadToEnd()
  if (-not $raw -or -not $raw.Trim()) { $raw = '{}' }
  $req = $raw | ConvertFrom-Json
  $action = [string]$req.action
  $stateDir = [string]$req.context.state_dir
  $snapshotDir = Join-Path $stateDir 'plugins\firewall'
  $snapshotPath = Join-Path $snapshotDir 'snapshot.json'
  function Read-Profiles {
    $profiles = Get-NetFirewallProfile -Profile Domain,Private,Public -ErrorAction Stop
    $rows = @()
    foreach ($p in $profiles) {
      $rows += [pscustomobject]@{ name = [string]$p.Name; enabled = [bool]$p.Enabled }
    }
    return $rows
  }
  function Save-Snapshot($profiles) {
    New-Item -ItemType Directory -Force -Path $snapshotDir | Out-Null
    $snap = [pscustomobject]@{ saved_at = (Get-Date).ToString('o'); profiles = $profiles }
    ($snap | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $snapshotPath -Encoding UTF8
  }
  switch ($action) {
    'status' {
      $rows = Read-Profiles
      $allEnabled = @($rows | Where-Object { -not $_.enabled }).Count -eq 0
      $allDisabled = @($rows | Where-Object { $_.enabled }).Count -eq 0
      Emit @{
        ok = $true
        data = @{ profiles = $rows; all_enabled = $allEnabled; all_disabled = $allDisabled; snapshot_exists = (Test-Path -LiteralPath $snapshotPath) }
        text = (($rows | ForEach-Object { "$($_.name)=$($_.enabled)" }) -join ', ')
      }
    }
    'disable' {
      $before = Read-Profiles
      Save-Snapshot $before
      Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled False -ErrorAction Stop
      $after = Read-Profiles
      $verified = @($after | Where-Object { $_.enabled }).Count -eq 0
      Emit @{
        ok = $true
        data = @{ before = $before; after = $after; snapshot = $snapshotPath; verified = $verified; state_dir = $stateDir }
        text = $(if ($verified) { 'Windows 防火墙已关闭（Domain/Private/Public）' } else { '防火墙关闭后读回校验不一致' })
        write_state = $(if ($verified) { 'verified' } else { 'mismatch' })
        effect_tier = 'applied_to_system'
      }
    }
    'enable' {
      $before = Read-Profiles
      Save-Snapshot $before
      Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -ErrorAction Stop
      $after = Read-Profiles
      $verified = @($after | Where-Object { -not $_.enabled }).Count -eq 0
      Emit @{
        ok = $true
        data = @{ before = $before; after = $after; snapshot = $snapshotPath; verified = $verified }
        text = $(if ($verified) { 'Windows 防火墙已开启（Domain/Private/Public）' } else { '防火墙开启后读回校验不一致' })
        write_state = $(if ($verified) { 'verified' } else { 'mismatch' })
        effect_tier = 'applied_to_system'
      }
    }
    'restore' {
      if (-not (Test-Path -LiteralPath $snapshotPath)) { Emit @{ ok = $false; error = '未找到防火墙快照文件，无法恢复'; phase = 'runtime' }; break }
      $snap = Get-Content -LiteralPath $snapshotPath -Raw -Encoding UTF8 | ConvertFrom-Json
      $expected = @($snap.profiles | ForEach-Object { [pscustomobject]@{ name = [string]$_.name; enabled = [bool]$_.enabled } })
      $before = Read-Profiles
      Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True -ErrorAction Stop
      foreach ($row in $expected) {
        $value = [bool]$row.enabled
        Set-NetFirewallProfile -Profile ([string]$row.name) -Enabled $value -ErrorAction Stop
      }
      $after = Read-Profiles
      $verified = $true
      foreach ($row in $expected) {
        $actual = @($after | Where-Object { $_.name -eq $row.name }) | Select-Object -First 1
        if ($null -eq $actual -or ([bool]$actual.enabled) -ne $row.enabled) { $verified = $false }
      }
      Emit @{
        ok = $true
        data = @{ before = $before; after = $after; snapshot = $snapshotPath; expected = $expected; verified = $verified }
        text = $(if ($verified) { '已按快照恢复防火墙状态' } else { '防火墙快照恢复后读回校验不一致' })
        write_state = $(if ($verified) { 'verified' } else { 'mismatch' })
        effect_tier = 'applied_to_system'
      }
    }
    default { Emit @{ ok = $false; error = "未知动作: $action"; phase = 'parse' } }
  }
} catch {
  Emit @{ ok = $false; error = $_.Exception.Message; phase = 'runtime' }
}
