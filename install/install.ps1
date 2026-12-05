# LogicPacks in one line on Windows, no licence, no account, no API key, no admin (PowerShell 5.1 or 7):
#   irm https://logicpacks.io/install.ps1 | iex
# 1. installs OpenCode (open source coding agent, https://opencode.ai) if it is missing: the official
#    release zip from GitHub into %USERPROFILE%\.opencode\bin (added to the user PATH)
# 2. runs OpenCode once, non-interactively, on its default free model: read https://logicpacks.io/setup.md
#    and follow it (install lp + the keyd task; there is no Windows app), then run lp doctor and report.
# The one run may use the shell, edit files, fetch web pages and write outside the current folder; that
# permission is passed for this run only and is not saved.
# Options: $env:LOGICPACKS_NO_AGENT=1 (install lp directly), $env:LOGICPACKS_MODEL, $env:LOGICPACKS_SITE, $env:SETUP_URL
& {
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
function Say($t) { Write-Host $t -ForegroundColor Cyan }
function Fail($t) { throw "LogicPacks install: $t" }

$Site = if ($env:LOGICPACKS_SITE) { $env:LOGICPACKS_SITE } else { 'https://logicpacks.io' }
$SetupUrl = if ($env:SETUP_URL) { $env:SETUP_URL } else { "$Site/setup.md" }
$Lp = Join-Path $env:USERPROFILE '.logicpacks\bin\lp.cmd'

if ($env:LOGICPACKS_NO_AGENT -eq '1') {
  Say 'LogicPacks: installing lp directly (LOGICPACKS_NO_AGENT=1)'
  Invoke-RestMethod -UseBasicParsing -Uri "$Site/lp.ps1" | Invoke-Expression
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  & $Lp doctor
  $ErrorActionPreference = $old
  return
}

# ---------------------------------------------------------------- OpenCode
$Oc = $null
$c = Get-Command opencode.exe, opencode.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($c) { $Oc = $c.Source }
$OcDir = Join-Path $env:USERPROFILE '.opencode\bin'
if (-not $Oc -and (Test-Path (Join-Path $OcDir 'opencode.exe'))) { $Oc = Join-Path $OcDir 'opencode.exe' }
if (-not $Oc) {
  if (-not [Environment]::Is64BitOperatingSystem) { Fail 'OpenCode needs 64-bit Windows.' }
  $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'x64' }
  # OpenCode 1.x is what its official installer installs (the npm package opencode-ai tracks it).
  $ver = (Invoke-RestMethod -UseBasicParsing -Uri 'https://registry.npmjs.org/opencode-ai/latest').version
  $zipUrl = "https://github.com/anomalyco/opencode/releases/download/v$ver/opencode-windows-$arch.zip"
  Say "LogicPacks: installing OpenCode $ver (open source agent) from $zipUrl ..."
  $Work = Join-Path ([IO.Path]::GetTempPath()) ('oc-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $Work | Out-Null
  try {
    $zip = Join-Path $Work 'opencode.zip'
    $Curl = Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Curl) {
      $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
      & $Curl.Source -fsSL --retry 3 -o $zip $zipUrl
      $ErrorActionPreference = $old
      if ($LASTEXITCODE -ne 0) { Fail "OpenCode download failed ($zipUrl)." }
    } else { Invoke-WebRequest -UseBasicParsing -Uri $zipUrl -OutFile $zip }
    Expand-Archive -Force -LiteralPath $zip -DestinationPath $Work
    $exe = Get-ChildItem -Path $Work -Filter opencode.exe -Recurse | Select-Object -First 1
    if (-not $exe) { Fail 'the OpenCode zip has no opencode.exe.' }
    New-Item -ItemType Directory -Force -Path $OcDir | Out-Null
    Copy-Item -Force -LiteralPath $exe.FullName -Destination (Join-Path $OcDir 'opencode.exe')
  } finally { Remove-Item -Recurse -Force -LiteralPath $Work -ErrorAction SilentlyContinue }
  $Oc = Join-Path $OcDir 'opencode.exe'
  $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
  if (($UserPath -split ';') -notcontains $OcDir) { [Environment]::SetEnvironmentVariable('Path', "$UserPath;$OcDir".Trim(';'), 'User') }
  $env:Path = "$env:Path;$OcDir"
}
$old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
Say "LogicPacks: OpenCode $((& $Oc --version 2>$null | Out-String).Trim()) at $Oc"
$ErrorActionPreference = $old

# ---------------------------------------------------------------- bootstrap run
$Prompt = "Set up LogicPacks on this computer (Windows, user $env:USERNAME, home $env:USERPROFILE). Fetch $SetupUrl and follow every step in it yourself, running the commands with your shell tool (PowerShell commands: run them with powershell -NoProfile -ExecutionPolicy Bypass -Command). The site for the scripts it names is $Site. There is no LogicPacks app for Windows: install lp and keyd only. Do not ask me questions: this is a non-interactive install. Only change files under $env:USERPROFILE\.logicpacks and the user PATH; never read or print key values, the vault, or keyd.json. When done, run $Lp doctor and report its full output, what you installed and where, and anything that failed."
Say "LogicPacks: OpenCode is now following $SetupUrl (a few minutes; free model, no key)..."
$env:OPENCODE_CONFIG_CONTENT = '{"permission":{"bash":"allow","edit":"allow","webfetch":"allow","external_directory":"allow"}}'
$env:LOGICPACKS_SITE = $Site
$args2 = @('run')
if ($env:LOGICPACKS_MODEL) { $args2 += @('-m', $env:LOGICPACKS_MODEL) }
Push-Location $env:USERPROFILE
try {
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  & $Oc @args2 $Prompt
  $code = $LASTEXITCODE
  $ErrorActionPreference = $old
} finally {
  Pop-Location
  Remove-Item Env:\OPENCODE_CONFIG_CONTENT -ErrorAction SilentlyContinue
}
if ($code -ne 0) { Fail 'the OpenCode run failed. Rerun, or set $env:LOGICPACKS_NO_AGENT=1 to install without an agent.' }
if (-not (Test-Path -LiteralPath $Lp)) { Fail "the agent finished but $Lp is not there. Rerun with `$env:LOGICPACKS_NO_AGENT=1." }
Say "LogicPacks: done. lp is $Lp (in Windows PowerShell 5.1 type lp.cmd; open a new window so PATH has it)."
}
