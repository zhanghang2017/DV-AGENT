param([switch]$Apply)
$ErrorActionPreference = 'Stop'
$taskRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..')).TrimEnd('\')
if (-not (Test-Path -LiteralPath (Join-Path $taskRoot 'src\desktop\main.ts'))) { throw 'Project root not recognized' }
$running = @(Get-CimInstance Win32_Process | Where-Object {
  ($_.Name -in @('DV-AGENT.exe','makensis.exe')) -or
  ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($taskRoot + '\',[StringComparison]::OrdinalIgnoreCase) -and
    ($_.Name -in @('electron.exe','dv-agent-ai.exe') -or ($_.Name -eq 'python.exe' -and $_.CommandLine -match '-m\s+dv_agent')))
})
if ($running.Count) { throw 'Close DV-AGENT and finish packaging before cleanup' }
if (Test-Path -LiteralPath (Join-Path $taskRoot 'data\checkpoint.json')) { throw 'Recover the pending data commit before cleanup' }

function Resolve-Target([string]$Relative) {
  $absolute = [IO.Path]::GetFullPath((Join-Path $taskRoot $Relative))
  if (-not $absolute.StartsWith($taskRoot + '\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Target outside workspace' }
  return $absolute
}
function Get-SafeFiles([string]$Target) {
  $entry = Get-Item -LiteralPath $Target -Force
  if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw ('Refusing linked path: ' + $entry.FullName) }
  if (-not $entry.PSIsContainer) { return $entry }
  foreach ($child in Get-ChildItem -LiteralPath $Target -Force) { Get-SafeFiles $child.FullName }
}

$items = @('build','artifacts','data\legacy-backup','data\upgrade-0.3-backup','data\upgrade-0.3.1-backup','data\Partitions\designer','data\DevToolsActivePort')
$caches = @('Cache','Code Cache','GPUCache','GPUPersistentCache','DawnGraphiteCache','DawnWebGPUCache','GrShaderCache','ShaderCache')
foreach ($parent in @('data','data\Partitions\browser')) { foreach ($cache in $caches) { $items += Join-Path $parent $cache } }
if (Test-Path -LiteralPath (Join-Path $taskRoot 'packages\ai')) {
  # Traverse only the source tree, never dependency environments or linked folders.
  $null = @(Get-SafeFiles (Join-Path $taskRoot 'packages\ai'))
  $items += @(Get-ChildItem -LiteralPath (Join-Path $taskRoot 'packages\ai') -Directory -Recurse -Filter '__pycache__' | ForEach-Object { $_.FullName.Substring($taskRoot.Length + 1) })
}
$version = (Get-Content -LiteralPath (Join-Path $taskRoot 'package.json') -Raw -Encoding UTF8 | ConvertFrom-Json).version
$installer = 'DV-AGENT Setup ' + $version + '.exe'
if (Test-Path -LiteralPath (Join-Path $taskRoot ('release\' + $installer))) {
  $items += @(Get-ChildItem -LiteralPath (Join-Path $taskRoot 'release') -File -Filter 'DV-AGENT Setup *.exe*' | Where-Object { $_.Name -ne $installer -and $_.Name -ne ($installer + '.blockmap') } | ForEach-Object { 'release\' + $_.Name })
}
$targets = @($items | Select-Object -Unique | ForEach-Object { $target = Resolve-Target $_; if (Test-Path -LiteralPath $target) { $target } })
# Validate every target and descendant before any deletion.
$bytes = 0L
foreach ($target in $targets) { foreach ($file in @(Get-SafeFiles $target)) { $bytes += $file.Length } }

$protected = @('data\dv-agent.sqlite','data\dv-agent.sqlite-wal','data\dv-agent.sqlite-shm','data\models.json','data\browser-v2.json','data\runs.json','data\tabs.json','data\Local State','data\Preferences','data\Network','data\Local Storage','data\Session Storage','data\IndexedDB','data\Partitions\browser')
$hashes = @{}
if ($Apply) {
  foreach ($relative in $protected) {
    $target = Resolve-Target $relative
    if (-not (Test-Path -LiteralPath $target)) { continue }
    foreach ($file in @(Get-SafeFiles $target)) {
      $excluded = $false
      foreach ($removed in $targets) { if ($file.FullName -eq $removed -or $file.FullName.StartsWith($removed + '\',[StringComparison]::OrdinalIgnoreCase)) { $excluded = $true; break } }
      if (-not $excluded) { $hashes[$file.FullName] = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash }
    }
  }
}
foreach ($target in $targets) {
  $label = if ($Apply) { 'Deleting ' } else { 'Would delete ' }
  Write-Output ($label + $target.Substring($taskRoot.Length + 1))
  if ($Apply) { Remove-Item -LiteralPath $target -Recurse -Force }
}
if ($Apply) {
  foreach ($file in $hashes.Keys) { if (-not (Test-Path -LiteralPath $file) -or (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $hashes[$file]) { throw ('Protected data changed: ' + $file) } }
  Write-Output ('Protected files verified unchanged: ' + $hashes.Count)
}
Write-Output ('Cleanup candidates: ' + [math]::Round($bytes / 1MB,2) + ' MiB')
