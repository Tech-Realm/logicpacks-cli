# Chocolatey install for lpc (PyPI package `logicpacks`). Windows PowerShell 5.1 and PowerShell 7.
# Installs logicpacks for the CURRENT USER only:
#   1. `uv tool install logicpacks==<version>` when uv is on PATH (or /Method:uv), else
#   2. `<python> -m pip install --user logicpacks==<version>` with Python 3.9+ (py launcher or python.exe).
# Then it adds Chocolatey shims for lpc.exe and logicpacks.exe (Install-BinFile). Nothing else system-wide:
# no machine PATH edits, no services, no scheduled tasks, no Python install.
# Package parameters: choco install lpc --params "'/Method:uv'"  or  "'/Method:pip'"
# Environment override (same values): LPC_CHOCO_METHOD
$ErrorActionPreference = 'Stop'

$PackageName = 'logicpacks'
$ToolsDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$StateFile = Join-Path $ToolsDir 'lpc-install-state.txt'
$ChocoVersion = $env:ChocolateyPackageVersion
if (-not $ChocoVersion) { throw 'lpc: ChocolateyPackageVersion is not set (run this through choco install).' }

# Chocolatey -> PyPI: 1.0.47.20270101 (package fix) -> 1.0.47 ; 1.0.48-rc1 -> 1.0.48rc1 ; 1.0.48-rc.1 -> 1.0.48rc1
# The first three numbers of the part before '-' are the release; the prerelease label loses its dots and dashes;
# SemVer2 build metadata ('+...') is dropped.
$VersionParts = ($ChocoVersion -replace '\+.*$', '') -split '-', 2
$PyVersion = (($VersionParts[0] -split '\.')[0..2] -join '.')
if ($VersionParts.Count -gt 1) { $PyVersion += ($VersionParts[1] -replace '[.-]', '') }
$Spec = "$PackageName==$PyVersion"

function Test-Exe([string]$Name) {
  $c = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { return $c.Source }
  return $null
}

function Invoke-Native([string]$Exe, [string[]]$ArgList) {
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try { & $Exe @ArgList } finally { $ErrorActionPreference = $old }
  if ($LASTEXITCODE -ne 0) { throw "lpc: '$Exe $($ArgList -join ' ')' failed with exit code $LASTEXITCODE." }
}

function Find-Python {
  # The py launcher first, then python.exe. Skip the Microsoft Store stub in WindowsApps.
  $candidates = @()
  $py = Test-Exe 'py.exe'
  if ($py) { $candidates += , @($py, '-3') }
  $python = Test-Exe 'python.exe'
  if ($python -and ($python -notlike '*\WindowsApps\*')) { $candidates += , @($python) }
  foreach ($cand in $candidates) {
    $exe = $cand[0]
    $pre = @()
    if ($cand.Count -gt 1) { $pre = $cand[1..($cand.Count - 1)] }
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $ok = & $exe @pre -c 'import sys; print(1 if sys.version_info >= (3, 9) else 0)' 2>$null
    $ErrorActionPreference = $old
    if ($LASTEXITCODE -eq 0 -and "$ok".Trim() -eq '1') {
      $found = @($exe) + $pre
      return , $found
    }
  }
  return $null
}

$pp = @{}
if (Get-Command Get-PackageParameters -ErrorAction SilentlyContinue) { $pp = Get-PackageParameters }
$Method = ''
if ($pp['Method']) { $Method = "$($pp['Method'])".ToLower() }
elseif ($env:LPC_CHOCO_METHOD) { $Method = "$env:LPC_CHOCO_METHOD".ToLower() }
if ($Method -and ($Method -ne 'uv') -and ($Method -ne 'pip')) { throw "lpc: unknown /Method:$Method (use uv or pip)." }

$Uv = Test-Exe 'uv.exe'
if (-not $Method) {
  if ($Uv) { $Method = 'uv' } else { $Method = 'pip' }
}

$IsSystem = $false
try { $IsSystem = [Security.Principal.WindowsIdentity]::GetCurrent().IsSystem } catch { $IsSystem = $false }
if ($IsSystem) {
  Write-Warning 'lpc: running as SYSTEM, so the user install lands in the SYSTEM profile. Run choco from your own (elevated) account instead.'
}

$BinDir = $null
$PyCmd = @()
if ($Method -eq 'uv') {
  if (-not $Uv) { throw 'lpc: /Method:uv was asked for but uv.exe is not on PATH (https://docs.astral.sh/uv/).' }
  Write-Host "lpc: installing $Spec for $env:USERNAME with uv tool ..."
  Invoke-Native $Uv @('tool', 'install', '--force', $Spec)
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $BinDir = "$(& $Uv tool dir --bin 2>$null)".Trim()
  $ErrorActionPreference = $old
} else {
  $PyCmd = Find-Python
  if (-not $PyCmd) {
    throw 'lpc: needs Python 3.9+ (https://www.python.org/downloads/ or: winget install Python.Python.3.12) or uv (winget install astral-sh.uv). This package does not install Python system-wide.'
  }
  $PyExe = $PyCmd[0]
  $PyPre = @()
  if ($PyCmd.Count -gt 1) { $PyPre = $PyCmd[1..($PyCmd.Count - 1)] }
  Write-Host "lpc: installing $Spec for $env:USERNAME with pip --user ($PyExe) ..."
  Invoke-Native $PyExe ($PyPre + @('-m', 'pip', 'install', '--user', '--upgrade', '--disable-pip-version-check', $Spec))
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $BinDir = "$(& $PyExe @PyPre -c "import os, sysconfig; print(sysconfig.get_path('scripts', os.name + '_user'))" 2>$null)".Trim()
  $ErrorActionPreference = $old
}

if (-not $BinDir -or -not (Test-Path -LiteralPath $BinDir)) { throw "lpc: installed $Spec but could not find its scripts folder ($BinDir)." }

$Shimmed = @()
foreach ($name in @('lpc', 'logicpacks')) {
  $exe = Join-Path $BinDir "$name.exe"
  if (Test-Path -LiteralPath $exe) {
    Install-BinFile -Name $name -Path $exe
    $Shimmed += $name
  }
}
if ($Shimmed -notcontains 'logicpacks') { throw "lpc: logicpacks.exe is missing in $BinDir after the install." }
if ($Shimmed -notcontains 'lpc') { Write-Warning "lpc: this logicpacks version has no lpc.exe yet; use logicpacks." }

# Remember how it was installed so chocolateyuninstall.ps1 removes exactly that.
$state = @("method=$Method", "bindir=$BinDir", "shims=$($Shimmed -join ',')")
if ($Method -eq 'pip') { $state += "python=$($PyCmd -join '|')" }
Set-Content -LiteralPath $StateFile -Value $state -Encoding ASCII

Write-Host "lpc: done ($Method). Open a new terminal and run: lpc ."
