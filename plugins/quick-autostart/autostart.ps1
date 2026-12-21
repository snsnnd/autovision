$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch {}
function Emit($obj) { $obj | ConvertTo-Json -Depth 10 -Compress | Write-Output }
try {
  $raw = [Console]::In.ReadToEnd()
  if (-not $raw -or -not $raw.Trim()) { $raw = '{}' }
  $req = $raw | ConvertFrom-Json
  $action = [string]$req.action
  $params = $req.params
  if ($null -eq $params) { $params = [pscustomobject]@{} }
  $runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
  function Get-Entries {
    $rows = @()
    if (-not (Test-Path -LiteralPath $runKey)) { return $rows }
    $item = Get-ItemProperty -LiteralPath $runKey
    foreach ($prop in $item.PSObject.Properties) {
      if ($prop.Name -like 'PS*') { continue }
      $rows += [pscustomobject]@{ name = [string]$prop.Name; command = [string]$prop.Value }
    }
    return @($rows | Sort-Object name)
  }
  function Get-EntryValue([string]$name) {
    if (-not (Test-Path -LiteralPath $runKey)) { return $null }
    $item = Get-ItemProperty -LiteralPath $runKey
    $prop = $item.PSObject.Properties[$name]
    if ($null -eq $prop) { return $null }
    return [string]$prop.Value
  }
  switch ($action) {
    'status' {
      $filter = [string]$params.name
      $rows = @(Get-Entries)
      if ($filter) { $rows = @($rows | Where-Object { $_.name -eq $filter }) }
      $found = $false
      if ($filter) { $found = (Get-EntryValue $filter) -ne $null }
      Emit @{
        ok = $true
        data = @{ items = @($rows); count = $rows.Count; name = $filter; exists = $(if ($filter) { $found } else { $rows.Count -gt 0 }) }
        text = $(if ($filter) { if ($found) { "已存在启动项: $filter" } else { "未找到启动项: $filter" } } else { "当前用户有 $(@($rows).Count) 个登录启动项" })
      }
    }
    'enable' {
      $name = [string]$params.name
      $command = [string]$params.command
      if (-not $name -or $name.Length -gt 128) { Emit @{ ok = $false; error = '启动项名称必须为 1..128 字符'; phase = 'parse' }; break }
      if (-not $command) { Emit @{ ok = $false; error = '程序/命令不能为空'; phase = 'parse' }; break }
      if (-not (Test-Path -LiteralPath $runKey)) { New-Item -Path $runKey -Force | Out-Null }
      $before = Get-EntryValue $name
      Set-ItemProperty -LiteralPath $runKey -Name $name -Value $command
      $after = Get-EntryValue $name
      $verified = ($after -eq $command)
      Emit @{
        ok = $true
        data = @{ name = $name; command = $command; before = $before; after = $after; verified = $verified; registry_path = $runKey }
        text = $(if ($verified) { "已添加登录自启项: $name" } else { '写入后读回校验不一致' })
        write_state = $(if ($verified) { 'verified' } else { 'mismatch' })
        effect_tier = 'applied_to_system'
      }
    }
    'disable' {
      $name = [string]$params.name
      if (-not $name) { Emit @{ ok = $false; error = '启动项名称不能为空'; phase = 'parse' }; break }
      $before = Get-EntryValue $name
      if ($null -eq $before) {
        Emit @{
          ok = $true
          data = @{ name = $name; removed = $false; before = $null; after = $null; registry_path = $runKey }
          text = "未找到启动项，无需移除: $name"
          write_state = 'unchanged'
          effect_tier = 'noop'
        }
        break
      }
      Remove-ItemProperty -LiteralPath $runKey -Name $name
      $after = Get-EntryValue $name
      $verified = ($null -eq $after)
      Emit @{
        ok = $true
        data = @{ name = $name; removed = $verified; before = $before; after = $after; registry_path = $runKey }
        text = $(if ($verified) { "已移除登录自启项: $name" } else { '移除后读回校验不一致' })
        write_state = $(if ($verified) { 'verified' } else { 'mismatch' })
        effect_tier = 'applied_to_system'
      }
    }
    default { Emit @{ ok = $false; error = "未知动作: $action"; phase = 'parse' } }
  }
} catch {
  Emit @{ ok = $false; error = $_.Exception.Message; phase = 'runtime' }
}
