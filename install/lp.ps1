# Installs the LogicPacks Spaces command line tool (lp) for this Windows user, no admin:
#   irm https://logicpacks.io/lp.ps1 | iex
# Finds Python 3.9+ (py launcher or python.exe, never the Microsoft Store stub); if none is found it installs
# uv into %USERPROFILE%\.logicpacks\uv and a private Python 3.12 into %USERPROFILE%\.logicpacks\python.
# Downloads lp.pyz named in the release manifest, checks its SHA-256, installs it with a wrapper lp.cmd in
# %USERPROFILE%\.logicpacks\bin and puts that folder first on the user PATH.
# In Windows PowerShell 5.1 `lp` is an alias for Out-Printer: type `lp.cmd` there (cmd and PowerShell 7 take `lp`).
# Options: $env:LP_MANIFEST (manifest URL to try first), $env:LP_PYTHON (python.exe to use). Re-running upgrades.
& {
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
function Say($t) { Write-Host $t }
function Fail($t) { throw "lp install: $t" }

$LpDir = Join-Path $env:USERPROFILE '.logicpacks'
$Bin = Join-Path $LpDir 'bin'

function Test-Py($exe, $pre) {
  if (-not $exe) { return $false }
  if ($exe -like '*\WindowsApps\*') { return $false }   # Store stub: opens the Store instead of running
  try {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $null = & $exe @pre -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>$null
    $ok = ($LASTEXITCODE -eq 0); $ErrorActionPreference = $old; return $ok
  } catch { return $false }
}
function Resolve-Py($exe, $pre) {   # the real python.exe path (so the keyd task can use pythonw.exe next to it)
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $p = (& $exe @pre -c 'import sys; print(sys.executable)' 2>$null | Select-Object -First 1)
  $ErrorActionPreference = $old
  return "$p".Trim()
}

$Py = $null
if ($env:LP_PYTHON -and (Test-Py $env:LP_PYTHON @())) { $Py = $env:LP_PYTHON }
if (-not $Py) {
  $own = Get-ChildItem -Path (Join-Path $LpDir 'python') -Filter python.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($own -and (Test-Py $own.FullName @())) { $Py = $own.FullName }
}
if (-not $Py) {
  $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($launcher -and (Test-Py $launcher.Source @('-3'))) { $Py = Resolve-Py $launcher.Source @('-3') }
}
if (-not $Py) {
  foreach ($c in (Get-Command python.exe, python3.exe -CommandType Application -ErrorAction SilentlyContinue)) {
    if (Test-Py $c.Source @()) { $Py = Resolve-Py $c.Source @(); break }
  }
}
if (-not $Py) {
  Say "No Python 3.9+ found: installing a private Python 3.12 for lp in $LpDir\python (uv, no admin)..."
  $UvDir = Join-Path $LpDir 'uv'
  New-Item -ItemType Directory -Force -Path $UvDir | Out-Null
  $env:UV_INSTALL_DIR = $UvDir; $env:UV_NO_MODIFY_PATH = '1'; $env:INSTALLER_NO_MODIFY_PATH = '1'
  Invoke-RestMethod -UseBasicParsing -Uri 'https://astral.sh/uv/install.ps1' | Invoke-Expression
  $Uv = Join-Path $UvDir 'uv.exe'
  if (-not (Test-Path -LiteralPath $Uv)) { Fail 'could not install uv (https://astral.sh/uv). Install Python 3.9+ and run this again.' }
  $env:UV_PYTHON_INSTALL_DIR = Join-Path $LpDir 'python'
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  & $Uv python install 3.12 2>&1 | Out-Null
  $Py = (& $Uv python find --managed-python 3.12 2>$null | Select-Object -First 1)
  $ErrorActionPreference = $old
  if (-not (Test-Py "$Py".Trim() @())) { Fail 'uv could not install Python 3.12.' }
  $Py = "$Py".Trim()
}
Say "Python: $Py"

$Work = Join-Path ([IO.Path]::GetTempPath()) ('lp-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $Work | Out-Null
try {
  $Man = $null; $Release = $null
  $urls = @($env:LP_MANIFEST, 'https://downloads.logicpacks.io/lp/latest.json', 'https://logicpacks.io/lp/latest.json') | Where-Object { $_ }
  foreach ($u in $urls) {
    try { $r = Invoke-RestMethod -UseBasicParsing -TimeoutSec 20 -Uri $u; if ($r.sha256 -and $r.url) { $Release = $r; $Man = $u; break } } catch { }
  }
  if (-not $Release) { Fail "could not download the lp release manifest (tried $($urls -join ', '))." }
  Say "Downloading lp $($Release.version) ($($Release.url))..."
  $Pyz = Join-Path $Work 'lp.pyz'
  Invoke-WebRequest -UseBasicParsing -Uri $Release.url -OutFile $Pyz
  $Got = (Get-FileHash -Algorithm SHA256 -LiteralPath $Pyz).Hash.ToLower()
  if ($Got -ne "$($Release.sha256)".ToLower()) { Fail "checksum mismatch (expected $($Release.sha256), got $Got). Nothing was installed." }
  Say 'Checksum OK.'
  New-Item -ItemType Directory -Force -Path $Bin | Out-Null
  Copy-Item -Force -LiteralPath $Pyz -Destination (Join-Path $Bin 'lp.pyz')
} finally { Remove-Item -Recurse -Force -LiteralPath $Work -ErrorAction SilentlyContinue }

$Cmd = "@echo off`r`nrem LogicPacks Spaces lp (installed by lp.ps1)`r`n`"$Py`" `"%~dp0lp.pyz`" %*`r`n"
[IO.File]::WriteAllText((Join-Path $Bin 'lp.cmd'), $Cmd, [Text.Encoding]::ASCII)
[IO.File]::WriteAllText((Join-Path $Bin 'logicpacks.cmd'), $Cmd, [Text.Encoding]::ASCII)  # same tool; `lp` is Out-Printer in PowerShell 5.1

if ($Man -notlike 'https://downloads.logicpacks.io/*') {
  $cfgPath = Join-Path $LpDir 'config.json'
  $cfg = @{}
  if (Test-Path -LiteralPath $cfgPath) { try { (Get-Content -Raw -LiteralPath $cfgPath | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cfg[$_.Name] = $_.Value } } catch { } }
  $cfg['update_url'] = $Man
  [IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
}

# user PATH: ~/.logicpacks/bin first
$UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$parts = @($UserPath -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ne $Bin) })
[Environment]::SetEnvironmentVariable('Path', (@($Bin) + $parts) -join ';', 'User')
if (($env:Path -split ';') -notcontains $Bin) { $env:Path = "$Bin;$env:Path" }

$old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
$v = (& (Join-Path $Bin 'lp.cmd') --version 2>&1 | Out-String).Trim()
$ErrorActionPreference = $old
if ($v -notmatch '^lp ') { Fail "lp was installed but does not run: $Bin\lp.cmd --version said: $v" }
Say "Installed $v at $Bin\lp.cmd"
# the vetted crypto library lp uses (pyca/cryptography), once per Python, into %USERPROFILE%\.logicpacks\lib\py3X
$ErrorActionPreference = 'Continue'
$env:PYTHONPATH = (Join-Path $Bin 'lp.pyz')
$dv = (& $Py -m lp.deps 2>&1 | Out-String).Trim()
$dok = $LASTEXITCODE -eq 0
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$ErrorActionPreference = $old
if (-not $dok) { Fail "could not install the 'cryptography' library for $Py`: $dv" }
Say "Crypto library: $dv"
Say 'In Windows PowerShell 5.1 type lp.cmd (plain lp is the Out-Printer alias there); cmd and PowerShell 7 take lp.'
}
