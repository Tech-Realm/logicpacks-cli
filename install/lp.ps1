# LogicPacks installer for Windows (PowerShell 5.1 or 7). No admin, no account.
#   irm https://logicpacks.io/install.ps1 | iex                    install the logicpacks CLI
#   $env:LOGICPACKS_REPO='github.com/owner/repo'; irm https://logicpacks.io/install.ps1 | iex
#                                                                   ...and start working on that repo with AI
#   & ([scriptblock]::Create((irm https://logicpacks.io/install.ps1))) github.com/owner/repo   (same, as an argument)
# (Same file as https://logicpacks.io/lp.ps1 and https://logicpacks.io/start.ps1.)
#
# Install: finds Python 3.9+ (py launcher or python.exe, never the Microsoft Store stub); if none is found it installs
# uv into %USERPROFILE%\.logicpacks\uv and a private Python 3.12 into %USERPROFILE%\.logicpacks\python.
# Downloads lp.pyz named in the release manifest, checks its SHA-256, installs it with wrappers lp.cmd and
# logicpacks.cmd in %USERPROFILE%\.logicpacks\bin and puts that folder first on the user PATH.
# In Windows PowerShell 5.1 `lp` is an alias for Out-Printer: type `logicpacks` there.
# Start (with a repo, or $env:LOGICPACKS_START=1 to pick one). It lists what it will add and asks once, before anything:
#   an AI agent (Claude Code, Codex, Cursor or OpenCode if installed; with none it installs OpenCode, open source,
#   into %USERPROFILE%\.opencode\bin, using OpenCode's free model: no account, no API key), `logicpacks mcp install
#   <agent> --apply`, `logicpacks add github.com/owner/repo --clone` (runs on local mocks, no keys), then opens the
#   agent in the repo with a starter prompt.
# Options (environment): LOGICPACKS_YES=1 (no questions), LOGICPACKS_AGENT=opencode|claude|codex|cursor,
#   LOGICPACKS_MODEL=provider/model, LOGICPACKS_RUN=1 (one non-interactive agent run), LP_MANIFEST, LP_PYTHON.
# Undo: logicpacks uninstall. OpenCode, if this installed it: Remove-Item -Recurse ~\.opencode, ~\.config\opencode,
#   ~\.local\share\opencode. A cloned repo is a normal folder: delete it when you are done.
& {
param([string]$Repo)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
function Say($t) { Write-Host $t }
function Fail($t) { throw "logicpacks install: $t" }
function Have($n) { [bool](Get-Command $n -ErrorAction SilentlyContinue) }
function Native([scriptblock]$b) { $o = $ErrorActionPreference; $ErrorActionPreference = 'Continue'; try { & $b } finally { $ErrorActionPreference = $o } }
$Site = if ($env:LOGICPACKS_SITE) { $env:LOGICPACKS_SITE } else { 'https://logicpacks.io' }
$FreeModel = 'opencode/big-pickle'   # OpenCode Zen's free model (no account, no key)
$Yes = $env:LOGICPACKS_YES -eq '1'; $Agent = $env:LOGICPACKS_AGENT; $Model = $env:LOGICPACKS_MODEL; $Run = $env:LOGICPACKS_RUN -eq '1'
$Start = [bool]$Repo -or $env:LOGICPACKS_START -eq '1'
function HasText($file, $pattern) { $f = Join-Path $HOME $file; (Test-Path -LiteralPath $f) -and [bool](Select-String -Quiet -Pattern $pattern -LiteralPath $f) }
function Ask($q) { if ($Yes) { return '' }; return (Read-Host $q) }
$OcBin = Join-Path $HOME '.opencode\bin'
$env:Path = "$(Join-Path $HOME '.logicpacks\bin');$OcBin;$env:Path"

# ---------------------------------------------------------------- start: pick the repo, the agent, and ask once
if ($Start) {
  $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if ($admin -and $env:LOGICPACKS_ALLOW_ADMIN -ne '1') { Fail 'do not run the start flow as Administrator: open a normal PowerShell window (nothing needs admin).' }
  if (-not (Have git)) { Fail 'git is required: winget install Git.Git (or https://git-scm.com/download/win), then open a new window.' }
  if (-not $Repo) {
    $starters = @()
    try { $starters = @((Invoke-RestMethod -UseBasicParsing -TimeoutSec 10 "$Site/templates.txt") -split "`n" | Where-Object { $_ -match '^github\.com/' } | Select-Object -First 20) } catch {}
    if ($starters.Count -and -not $Yes) {
      Write-Host "Starters ($Site/templates):"; for ($i = 0; $i -lt $starters.Count; $i++) { Write-Host ("  {0}) {1}" -f ($i + 1), $starters[$i]) }
      $r = Ask 'Pick a number, or paste a GitHub repo'
      $Repo = if ($r -match '^\d+$') { ($starters[[int]$r - 1] -split '\s+')[0] } else { $r }
    } else { $Repo = Ask 'Paste a GitHub repo (owner/repo), or press Enter to start an empty project' }
  }
  $Slug = (("$Repo" -replace '^(https?://)?(www\.)?(github\.com|logicpacks\.io)/', '' -replace '\.git$', '').Trim('/') -split '/' | Select-Object -First 2) -join '/'
  if ($Slug) {
    if ($Slug -notmatch '^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$') { Fail "not a GitHub repo: $Repo (use owner/repo)" }
    $Dir = Join-Path (Get-Location) ($Slug -split '/')[1]
  } else { $Dir = Join-Path (Get-Location) 'my-app' }
  if (-not $Agent) {
    if (Have claude) { $Agent = 'claude' } elseif (Have codex) { $Agent = 'codex' } elseif (Have cursor-agent) { $Agent = 'cursor' } elseif (Have opencode) { $Agent = 'opencode' }
  }
  if ($Agent -and $Agent -notin 'opencode', 'claude', 'codex', 'cursor') { Fail 'LOGICPACKS_AGENT must be opencode, claude, codex or cursor' }
  $need = @('the logicpacks CLI into ~\.logicpacks (its own Python too, if this computer has none)')
  if (-not $Agent -or ($Agent -eq 'opencode' -and -not (Have opencode))) {
    $Agent = 'opencode'; $need += 'OpenCode (open source AI agent, opencode.ai) into ~\.opencode\bin, with its free model (no account, no key)'
  }
  $need += "the LogicPacks MCP server in $Agent's config (a backup is kept)"
  if ($Slug) { $need += "clone github.com/$Slug into $Dir, set to run on local mocks" }
  Write-Host 'LogicPacks will:' -ForegroundColor Cyan; $need + "then open $Agent in that folder with a starter prompt" | ForEach-Object { Write-Host "  - $_" }
  Write-Host "Undo any time: logicpacks uninstall (details: $Site/start)"
  if (-not $Yes -and (Ask 'Continue? [y/N]') -notmatch '^(y|yes)$') { Write-Host 'Nothing installed.'; return }
}

# ---------------------------------------------------------------- install lp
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
$null = & $Py -c 'import lp.deps' 2>$null
$hasDeps = $LASTEXITCODE -eq 0   # lp 1.0.22+; older releases need no extra library
$dv = if ($hasDeps) { (& $Py -m lp.deps 2>&1 | Out-String).Trim() } else { 'not needed for this lp version' }
$dok = (-not $hasDeps) -or $LASTEXITCODE -eq 0
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$ErrorActionPreference = $old
if (-not $dok) { Fail "could not install the 'cryptography' library for $Py`: $dv" }
Say "Crypto library: $dv"
Say 'In Windows PowerShell 5.1 type logicpacks (plain lp is the Out-Printer alias there); cmd and PowerShell 7 take lp.'

if (-not $Start) { Say "Next: start on a repo with AI: `$env:LOGICPACKS_REPO='github.com/owner/repo'; irm $Site/install.ps1 | iex"; return }

# ---------------------------------------------------------------- start: agent, MCP, repo on mocks, prompt
$Lp = Join-Path $Bin 'logicpacks.cmd'
if ($Agent -eq 'opencode' -and -not (Have opencode)) {
  $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'x64' }
  $ver = (Invoke-RestMethod -UseBasicParsing 'https://registry.npmjs.org/opencode-ai/latest').version
  $url = "https://github.com/anomalyco/opencode/releases/download/v$ver/opencode-windows-$arch.zip"
  Say "Installing OpenCode $ver (official release zip from GitHub)..."
  $tmp = Join-Path ([IO.Path]::GetTempPath()) ('oc-' + [guid]::NewGuid().ToString('N')); New-Item -ItemType Directory $tmp | Out-Null
  try {
    Invoke-WebRequest -UseBasicParsing $url -OutFile "$tmp\oc.zip"; Expand-Archive "$tmp\oc.zip" $tmp
    New-Item -ItemType Directory -Force $OcBin | Out-Null
    Copy-Item (Get-ChildItem $tmp -Filter opencode.exe -Recurse | Select-Object -First 1).FullName $OcBin -Force
  } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
  $up = [Environment]::GetEnvironmentVariable('Path', 'User')
  if (($up -split ';') -notcontains $OcBin) { [Environment]::SetEnvironmentVariable('Path', "$up;$OcBin".Trim(';'), 'User') }
}
$AB = @{ claude = 'claude'; codex = 'codex'; cursor = 'cursor-agent'; opencode = 'opencode' }[$Agent]
if (-not (Have $AB)) { Fail "$AB is not on PATH." }
if ($Agent -eq 'opencode' -and -not $Model) {
  $cfg = Join-Path $HOME '.config\opencode\opencode.json'; $auth = Join-Path $HOME '.local\share\opencode\auth.json'
  if (-not ((Test-Path $auth) -or (HasText '.config\opencode\opencode.json' '"model"'))) {
    $try = @($FreeModel) + @(Native { opencode models opencode 2>$null } | Where-Object { $_ -match '-free$' })
    foreach ($m in $try) { if ((Native { opencode run -m $m 'Reply with the single word OK' 2>$null } | Out-String) -match 'OK') { $Model = $m; break } }
    if ($Model) { Say "Model: $Model (OpenCode's free model: no account, no key; prompts go to OpenCode Zen)" }
    else {
      Say "OpenCode's free models are busy right now. Bring your own key instead (Anthropic, OpenAI, OpenRouter, ...)."
      if ((Ask "Add a key now with 'opencode auth login'? [y/N]") -match '^(y|yes)$') { opencode auth login } else { Say 'Later: opencode auth login' }
    }
  }
}
$done = switch ($Agent) {
  'claude' { Native { claude mcp get logicpacks *> $null }; $LASTEXITCODE -eq 0 }
  'codex' { HasText '.codex\config.toml' '^\[mcp_servers\.logicpacks\]' }
  'cursor' { HasText '.cursor\mcp.json' '"logicpacks"' }
  'opencode' { HasText '.config\opencode\opencode.json' '"logicpacks"' }
}
if ($done) { Say "LogicPacks is already connected to $Agent." } else { Native { & $Lp mcp install $Agent --apply } }
if ($Slug) {
  Say "Getting github.com/$Slug..."
  Native { & $Lp add "github.com/$Slug" --clone --dir $Dir }
  if ($LASTEXITCODE -ne 0) { Fail "logicpacks add github.com/$Slug failed." }
  $Prompt = 'Use logicpacks.io: read this pack, run the app on mocks, explain what it does, and ask me what I want to build or change. (The pack is LOGICPACKS.md in this folder.)'
} else {
  New-Item -ItemType Directory -Force $Dir | Out-Null
  $Prompt = "Use logicpacks.io: ask me what I want to build, suggest a starter from $Site/templates if one fits, then set it up here and run it."
}
Set-Location $Dir
Say "Opening $Agent in $Dir"; Say "Prompt: $Prompt"
$mArgs = if ($Model) { @('-m', $Model) } else { @() }
Native {
  if ($Run) {
    switch ($Agent) {
      'opencode' { $env:OPENCODE_CONFIG_CONTENT = '{"permission":{"bash":"allow","edit":"allow","webfetch":"allow","external_directory":"allow","read":"allow"}}'; opencode run @mArgs $Prompt }
      'claude' { claude -p --permission-mode acceptEdits --allowedTools 'Bash Read Edit Write WebFetch' $Prompt }
      'codex' { codex exec --full-auto $Prompt }
      'cursor' { cursor-agent -p --force $Prompt }
    }
  } elseif ($Agent -eq 'opencode') { opencode @mArgs --prompt $Prompt } else { & $AB $Prompt }
}
} $(if ($args.Count) { $args[0] } else { $env:LOGICPACKS_REPO })
