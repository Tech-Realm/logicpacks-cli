# Chocolatey uninstall for lpc. Windows PowerShell 5.1 and PowerShell 7.
# Removes the lpc / logicpacks shims and the current user's logicpacks install (uv tool or pip --user),
# using what chocolateyinstall.ps1 recorded. Files in %USERPROFILE%\.logicpacks (keys, packs, settings) stay.
$ErrorActionPreference = 'Stop'

$PackageName = 'logicpacks'
$ToolsDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$StateFile = Join-Path $ToolsDir 'lpc-install-state.txt'

$state = @{}
if (Test-Path -LiteralPath $StateFile) {
  foreach ($line in Get-Content -LiteralPath $StateFile) {
    $i = $line.IndexOf('=')
    if ($i -gt 0) { $state[$line.Substring(0, $i)] = $line.Substring($i + 1) }
  }
}

$shims = @('lpc', 'logicpacks')
if ($state['shims']) { $shims = $state['shims'] -split ',' | Where-Object { $_ } }
foreach ($name in $shims) {
  $exe = 'lpc.exe'
  if ($state['bindir']) { $exe = Join-Path $state['bindir'] "$name.exe" }
  Uninstall-BinFile -Name $name -Path $exe
}

function Invoke-Quiet([string]$Exe, [string[]]$ArgList) {
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { & $Exe @ArgList } finally { $ErrorActionPreference = $old }
  if ($LASTEXITCODE -ne 0) { Write-Warning "lpc: '$Exe $($ArgList -join ' ')' exited $LASTEXITCODE (already removed?)." }
}

$method = $state['method']
if ($method -eq 'uv') {
  $uv = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($uv) { Invoke-Quiet $uv.Source @('tool', 'uninstall', $PackageName) }
  else { Write-Warning 'lpc: uv.exe is gone; run `uv tool uninstall logicpacks` yourself if it comes back.' }
} elseif ($method -eq 'pip') {
  $py = @($state['python'] -split '\|' | Where-Object { $_ })
  if ($py.Count -gt 0 -and (Test-Path -LiteralPath $py[0])) {
    $pre = @()
    if ($py.Count -gt 1) { $pre = $py[1..($py.Count - 1)] }
    Invoke-Quiet $py[0] ($pre + @('-m', 'pip', 'uninstall', '--yes', '--disable-pip-version-check', $PackageName))
  } else { Write-Warning 'lpc: the Python used for the install is gone; nothing to pip uninstall.' }
} else {
  Write-Warning 'lpc: no install record found; removed the shims only.'
}

if (Test-Path -LiteralPath $StateFile) { Remove-Item -LiteralPath $StateFile -Force }
Write-Host 'lpc: removed. Your files in %USERPROFILE%\.logicpacks are kept.'
