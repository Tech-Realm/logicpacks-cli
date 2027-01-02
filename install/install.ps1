# lpc installer for Windows (PowerShell 5.1 or 7). No admin, no account, no API key.
#   irm https://logicpacks.io/install.ps1 | iex                         install or update lpc
#   $env:LPC_UNINSTALL=1; irm https://logicpacks.io/install.ps1 | iex   remove it again
#   & ([scriptblock]::Create((irm https://logicpacks.io/install.ps1))) -Uninstall   (same, as an argument)
#
# What it does (re-running it is safe: it skips what is already there and updates the rest):
#   1. uv: uses the uv already on your PATH. If there is none it downloads uv (astral.sh, pinned version below)
#      from its GitHub release, checks the SHA-256 written in this file and puts it in %USERPROFILE%\.logicpacks\uv.
#   2. `uv tool install logicpacks==<pinned version>`: the logicpacks package from PyPI in its own environment, on a
#      Python 3.12 that uv manages (no system Python needed). uv checks every file against the hashes PyPI lists.
#      This gives you `lpc` (and `logicpacks`).
#   3. puts uv's tool folder (`uv tool dir --bin`, usually %USERPROFILE%\.local\bin) on your user PATH.
#   4. `lpc update`: downloads the native parts lpc runs (the workspace server and Creative Studio) for this
#      computer from the LogicPacks GitHub releases, each checked against its SHA-256, into %USERPROFILE%\.logicpacks\bin.
#   5. prints the next step: `lpc .` in your project folder (and `lpc login`, optional).
#
# Options (environment, or as arguments through the scriptblock form): LPC_VERSION=X.Y.Z (-Version),
#   LPC_UNINSTALL=1 (-Uninstall), LPC_NO_FETCH=1 (-NoFetch), LPC_NO_MODIFY_PATH=1 (-NoModifyPath),
#   LPC_SPEC=<requirement or wheel path> (advanced/testing), LPC_PYTHON=<version or path> (default 3.12).
# Undo by hand: uv tool uninstall logicpacks; remove the uv tool folder from your user PATH if this script added it;
#   Remove-Item -Recurse $HOME\.logicpacks\uv (only if this script put uv there). Your keys and settings in
#   %USERPROFILE%\.logicpacks stay until you delete that folder yourself.
# The older `lp` start flow is still here: with $env:LOGICPACKS_REPO (or LOGICPACKS_START=1) set, it runs https://logicpacks.io/lp.ps1.
& {
param([string]$Version, [switch]$Uninstall, [switch]$NoFetch, [switch]$NoModifyPath)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$LpcVersionPin = '1.1.1.1'   # the logicpacks release this installer installs (bumped at each release)
$UvVersion = '0.14.0'      # uv used when none is installed; SHA-256 from its GitHub release
$UvSums = @{
  'x86_64-pc-windows-msvc'  = '4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f'
  'aarch64-pc-windows-msvc' = '8499027486706f43a068b484e8ff22cc2eafe84d9207da46de848832544ff404'
}
$Site = if ($env:LOGICPACKS_SITE) { $env:LOGICPACKS_SITE } else { 'https://logicpacks.io' }

function Say([string]$t) { Write-Host $t }
function Warn([string]$t) { Write-Host "lpc install: $t" -ForegroundColor Yellow }
function Fail([string]$t) { throw "lpc install: $t" }
function Invoke-Native([scriptblock]$b) {
  # run a native command without PowerShell turning its stderr into errors; return its exit code
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & $b | Out-Host; return $LASTEXITCODE } finally { $ErrorActionPreference = $old }
}
function Read-Native([scriptblock]$b) {
  # a native command's stdout lines (stderr dropped), without PowerShell 5.1 turning stderr into errors
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { return @(& $b 2>$null) } finally { $ErrorActionPreference = $old }
}

if (-not $Version) { $Version = if ($env:LPC_VERSION) { $env:LPC_VERSION } else { $LpcVersionPin } }
if ($Version -notmatch '^[0-9A-Za-z.+-]+$') { Fail "not a version: $Version" }
if ($env:LPC_UNINSTALL -eq '1') { $Uninstall = $true }
if ($env:LPC_NO_FETCH -eq '1') { $NoFetch = $true }
if ($env:LPC_NO_MODIFY_PATH -eq '1') { $NoModifyPath = $true }
if ($env:OS -ne 'Windows_NT') { Fail "this installer is for Windows. On macOS and Linux: curl -fsSL $Site/install.sh | sh" }
if ($env:LOGICPACKS_REPO -or $env:LOGICPACKS_START -eq '1') {
  # the lp start flow (repo + AI agent) lives in lp.ps1: hand over to it
  Say "Starting the lp start flow ($Site/lp.ps1)..."
  Invoke-RestMethod -UseBasicParsing -Uri "$Site/lp.ps1" | Invoke-Expression
  return
}

$LpDir = Join-Path $env:USERPROFILE '.logicpacks'
$UvDir = Join-Path $LpDir 'uv'
$OwnUv = Join-Path $UvDir 'uv.exe'
$Marker = Join-Path $UvDir '.installed-by-lpc'
$PathMarker = Join-Path $LpDir 'lpc-path-added.txt'

function Find-Uv {
  if (Test-Path -LiteralPath $OwnUv) { return $OwnUv }
  $c = Get-Command uv -ErrorAction SilentlyContinue
  if ($c) { return $c.Source }
  return $null
}
# SHA-256 and unzip through .NET, not Get-FileHash / Expand-Archive: Windows PowerShell 5.1 started from PowerShell 7 inherits
# PS7's PSModulePath and then cannot load those script-module commands ("Get-FileHash is not recognized").
function Get-Sha256([string]$path) {
  $s = [IO.File]::OpenRead($path)
  try { $h = [Security.Cryptography.SHA256]::Create(); try { return (-join ($h.ComputeHash($s) | ForEach-Object { $_.ToString('x2') })) } finally { $h.Dispose() } }
  finally { $s.Dispose() }
}
function Expand-Zip([string]$zip, [string]$dest) {
  Add-Type -AssemblyName System.IO.Compression.FileSystem
  [IO.Compression.ZipFile]::ExtractToDirectory($zip, $dest)
}
function Get-UserPath { $p = [Environment]::GetEnvironmentVariable('Path', 'User'); if ($p) { return $p } else { return '' } }
function Test-InPath([string]$list, [string]$dir) {
  $d = $dir.TrimEnd('\')
  foreach ($e in ($list -split ';')) { if ($e -and ($e.TrimEnd('\') -ieq $d)) { return $true } }
  return $false
}

# ---------------------------------------------------------------- uninstall
if ($Uninstall) {
  $Uv = Find-Uv
  if ($Uv -and ((Read-Native { & $Uv tool list }) -match '^logicpacks ')) {
    if ((Invoke-Native { & $Uv tool uninstall logicpacks }) -eq 0) { Say 'Removed the logicpacks tool (lpc, logicpacks).' }
  } else { Say 'lpc is not installed with uv: nothing to remove there.' }
  if (Test-Path -LiteralPath $PathMarker) {
    $dir = (Get-Content -Raw -LiteralPath $PathMarker).Trim()
    $kept = ((Get-UserPath) -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ine $dir.TrimEnd('\')) }) -join ';'
    [Environment]::SetEnvironmentVariable('Path', $kept, 'User')
    Remove-Item -Force -LiteralPath $PathMarker
    Say "Removed $dir from your user PATH."
  }
  if (Test-Path -LiteralPath $Marker) {
    foreach ($f in 'uv.exe', 'uvx.exe', 'uvw.exe', '.installed-by-lpc') { Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath (Join-Path $UvDir $f) }
    if (-not (Get-ChildItem -Force -LiteralPath $UvDir -ErrorAction SilentlyContinue)) { Remove-Item -Force -LiteralPath $UvDir }
    Say "Removed the uv this installer put in $UvDir"
  }
  Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath (Join-Path $LpDir 'lpc-install.json')
  Say "Done. Kept: $LpDir (your keys, settings and the downloaded native parts in $LpDir\bin). Delete that folder to remove them too."
  return
}

# ---------------------------------------------------------------- 1. uv
$Uv = Find-Uv
if ($Uv) {
  Say "uv: $Uv ($(Read-Native { & $Uv --version }))"
} else {
  $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
  $target = switch ($arch) { 'ARM64' { 'aarch64-pc-windows-msvc' } 'AMD64' { 'x86_64-pc-windows-msvc' } default { Fail "unsupported CPU: $arch (lpc runs on x64 and ARM64)" } }
  $base = if ($env:LPC_UV_BASE) { $env:LPC_UV_BASE } else { 'https://github.com/astral-sh/uv/releases/download' }
  $url = "$base/$UvVersion/uv-$target.zip"
  Say "Installing uv $UvVersion into $UvDir (from $url)..."
  $work = Join-Path ([IO.Path]::GetTempPath()) ('lpc-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $work | Out-Null
  try {
    $zip = Join-Path $work 'uv.zip'
    try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip } catch { Fail "could not download uv ($url): $($_.Exception.Message)" }
    $got = Get-Sha256 $zip
    if ($got -ne $UvSums[$target]) { Fail "uv checksum mismatch (expected $($UvSums[$target]), got $got). Nothing was installed." }
    Say 'uv checksum OK.'
    Expand-Zip $zip (Join-Path $work 'x')
    New-Item -ItemType Directory -Force -Path $UvDir | Out-Null
    foreach ($f in 'uv.exe', 'uvx.exe', 'uvw.exe') {
      $src = Get-ChildItem -Recurse -Filter $f -LiteralPath (Join-Path $work 'x') | Select-Object -First 1
      if ($src) { Copy-Item -Force -LiteralPath $src.FullName -Destination (Join-Path $UvDir $f) }
    }
    if (-not (Test-Path -LiteralPath $OwnUv)) { Fail 'the uv archive has no uv.exe.' }
    Set-Content -LiteralPath $Marker -Value 'installed by the lpc installer'
  } finally { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue -LiteralPath $work }
  $Uv = $OwnUv
}

# ---------------------------------------------------------------- 2. logicpacks (lpc)
$Spec = if ($env:LPC_SPEC) { $env:LPC_SPEC } else { "logicpacks==$Version" }
$Py = if ($env:LPC_PYTHON) { $env:LPC_PYTHON } else { '3.12' }
Say "Installing $Spec with uv (Python $Py)..."
$oldPref = $env:UV_PYTHON_PREFERENCE
$env:UV_PYTHON_PREFERENCE = 'only-managed'   # uv's own Python build (checked by uv), never the Microsoft Store stub
try { $rc = Invoke-Native { & $Uv tool install --python $Py $Spec } } finally { $env:UV_PYTHON_PREFERENCE = $oldPref }
if ($rc -ne 0) { Fail "uv could not install $Spec (see above). If another logicpacks or lpc is in the way, remove it (pipx uninstall logicpacks) and run this again." }
$Bin = (Read-Native { & $Uv tool dir --bin }) | Select-Object -First 1
if (-not $Bin) { Fail 'uv tool dir --bin failed.' }
$Bin = $Bin.Trim()
$Lpc = Join-Path $Bin 'lpc.exe'
if (-not (Test-Path -LiteralPath $Lpc)) { Fail "$Spec was installed but has no lpc command ($Lpc). Pick a newer version: `$env:LPC_VERSION='X.Y.Z'" }
$LpcV = (Read-Native { & $Lpc --version }) | Select-Object -First 1
if (-not $LpcV) { Fail "lpc was installed but does not run: $Lpc --version" }
Say "Installed: $LpcV at $Lpc"

# ---------------------------------------------------------------- 3. PATH
$newShell = $false
if (-not (Test-InPath (Get-UserPath) $Bin)) {
  if ($NoModifyPath) {
    Say "Not changing your user PATH (LPC_NO_MODIFY_PATH). Add $Bin to it yourself."
  } else {
    $up = Get-UserPath
    $joined = if ($up) { "$Bin;$up" } else { $Bin }
    [Environment]::SetEnvironmentVariable('Path', $joined, 'User')
    New-Item -ItemType Directory -Force -Path $LpDir | Out-Null
    Set-Content -LiteralPath $PathMarker -Value $Bin
    Say "Added $Bin to your user PATH."
    $newShell = $true
  }
}
if (-not (Test-InPath $env:Path $Bin)) { $env:Path = "$Bin;$env:Path" }   # this window too

New-Item -ItemType Directory -Force -Path $LpDir | Out-Null
(@{ method = 'install.ps1'; uv = $Uv; spec = $Spec; bin = $Bin } | ConvertTo-Json -Compress) | Set-Content -LiteralPath (Join-Path $LpDir 'lpc-install.json')

# ---------------------------------------------------------------- 4. native parts
if ($NoFetch) {
  Say 'Skipped the native download (LPC_NO_FETCH): lpc gets it on first run.'
} else {
  # the binaries this lpc was tested with: "lpc 1.1.0 (binaries 0.1.0)"
  $Bv = (Read-Native { & $Lpc --version }) -join ' '
  if ($Bv -match '\(binaries ([^)]+)\)' -and (Invoke-Native { & $Lpc update --version $Matches[1] }) -eq 0) {
    Say 'Native parts ready.'
  } else {
    Warn 'could not download the native parts now (see above). lpc tries again on first run; or run: lpc update'
  }
}
$global:LASTEXITCODE = 0   # lpc is installed: the one-liner succeeds (scripts and CI read this)

# ---------------------------------------------------------------- 5. next step
Say ''
Say 'lpc is ready.'
if ($newShell) { Say 'New terminal windows find lpc; this one already does.' }
Say 'Next: cd into your project and run   lpc .'
Say 'Optional: lpc login (LogicPacks credits; your own AI keys work without it)'
Say "Uninstall: `$env:LPC_UNINSTALL=1; irm $Site/install.ps1 | iex"
} @args
