# lpc uninstaller for Windows (also runs in pwsh on macOS/Linux). Keeps your data (vault, keys, spaces, notes, chats,
# settings) unless -Purge.
#   powershell -ExecutionPolicy Bypass -File uninstall.ps1               stop lpc, remove the lpc tool, native parts, caches, integrations
#   powershell -ExecutionPolicy Bypass -File uninstall.ps1 -Purge -Yes   also delete everything else in %USERPROFILE%\.logicpacks
#
# Steps:
#   1. stop running lpc servers (`lpc stop --all`, when lpc is on PATH).
#   2. `logicpacks uninstall --yes` (when installed): stops keyd and the key host, removes the keyd logon task, lp's MCP
#      entries in Claude Code / Codex / OpenCode / Cursor / Gemini and the .lp-managed skills. Agent configs that still
#      name logicpacks afterwards are listed as hints.
#   3. remove the tool install: `uv tool uninstall logicpacks` and/or `pipx uninstall logicpacks` when that tool lists it
#      (uv on PATH, in LP_HOME\uv or the installer's %USERPROFILE%\.logicpacks\uv); Scoop / Chocolatey / winget are only named.
#   4. remove the folder install.ps1 put on your user PATH (lpc-path-added.txt, in LP_HOME or %USERPROFILE%\.logicpacks)
#      and the .logicpacks\bin entry lp.ps1 added.
#   5. remove "Open with LogicPacks" from the Explorer folder menu (HKCU\Software\Classes\Directory[\Background]\shell\LogicPacks).
#   6. delete the program parts of .logicpacks (LP_HOME): $RemoveNames below, and the installer's own files in
#      %USERPROFILE%\.logicpacks when LP_HOME is elsewhere. Everything else is KEPT and listed: vault, keys, spaces,
#      notes, ws\ (workspace chats, checkpoints, keys, shares), hub\ (hub settings).
#   7. -Purge: delete the whole LP_HOME folder. Needs -Yes, or typing "purge" at the prompt.
# Options: -Purge, -Yes (no prompt, for agents), -Json (one JSON summary on stdout), -DryRun, -Help.
#   (--purge / --yes / --json / --dry-run / --help work too.)
# Exit codes: 0 done, 1 done with errors (listed), 2 bad option, 3 -Purge without a confirm (nothing changed),
#   4 refused: USERPROFILE/HOME (or LP_HOME) empty, relative or a drive/file-system root.
# LPC_UNINSTALL_NO_SYSTEM=1 (tests): touch only files; the user PATH and the registry are left alone.
# Links and junctions are removed as links: their targets are never followed (also on Windows PowerShell 5.1).
param([switch]$Purge, [switch]$Yes, [switch]$Json, [switch]$DryRun, [switch]$Help)
# (a plain script, not an advanced one: unknown switches such as -Force land in $args and exit 2 below)
Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

# program parts, removed by default (a superset of lp/uninstall.py PROGRAM; tests check it equals uninstall.sh's list).
# Never ws or hub: they hold workspace chats, checkpoints, per-workspace keys, share state and hub settings.
$RemoveNames = @('bin', 'shim-bin', 'pyshim', 'uv', 'ca', 'keyd.json', 'keyd.log', 'keyd.out', 'run-prefs.txt', 'host.json', 'skill-suggestions.json', 'mcp.log', 'run', 'cache', 'tmp', 'lpc-install.json', 'lpc-offered', 'lpc-path-added.txt', 'open-with-lpc')
# what install.ps1 writes under %USERPROFILE%\.logicpacks even when LP_HOME is set (uv only with its .installed-by-lpc marker)
$InstallerNames = @('lpc-install.json', 'lpc-offered', 'lpc-path-added.txt', 'open-with-lpc')

$Bad = $null
foreach ($a in @($args | Where-Object { $_ })) {
  switch ([string]$a) {
    '--purge' { $Purge = $true } '--yes' { $Yes = $true } '-y' { $Yes = $true } '--json' { $Json = $true }
    '--dry-run' { $DryRun = $true } '--help' { $Help = $true } '-h' { $Help = $true }
    default { if (-not $Bad) { $Bad = [string]$a } }
  }
}
if ($Help) { Get-Content -LiteralPath $PSCommandPath -TotalCount 25 | ForEach-Object { $_ -replace '^# ?', '' }; exit 0 }

function Say([string]$t) { if ($Json) { [Console]::Error.WriteLine($t) } else { Write-Output $t } }
function Out-Json($o) { Write-Output ($o | ConvertTo-Json -Depth 4 -Compress) }
function JFail([int]$code, [string]$err, [string]$t) { Say $t; if ($Json) { Out-Json ([ordered]@{ ok = $false; error = $err; message = $t }) }; exit $code }
function Refuse([string]$t) { JFail 4 'refused' "refused: $t" }
function Test-Root([string]$p) {
  if (-not $p) { return $true }
  $t = $p.TrimEnd('\', '/')
  return ($t -eq '' -or $t -match '^[A-Za-z]:$' -or $t -match '^\\\\[^\\]+\\[^\\]+$')
}
function Test-Abs([string]$p) { return ($p -match '^[A-Za-z]:[\\/]' -or $p -match '^\\\\' -or $p.StartsWith('/')) }

if ($Bad) { JFail 2 'bad_option' "unknown option: $Bad (try -Help)" }

# ---------------------------------------------------------------- safety: absolute, non-root homes only
$IsWin = ($env:OS -eq 'Windows_NT')
$NoSys = ($env:LPC_UNINSTALL_NO_SYSTEM -eq '1')
$HomeDir = if ($IsWin) { $env:USERPROFILE } else { $env:HOME }
if (Test-Root $HomeDir) { Refuse 'USERPROFILE/HOME is empty or a root folder; nothing was changed' }
if (-not (Test-Abs $HomeDir)) { Refuse "USERPROFILE/HOME is not an absolute path ($HomeDir)" }
$Lpd = if ($env:LP_HOME) { $env:LP_HOME } else { Join-Path $HomeDir '.logicpacks' }
if (Test-Root $Lpd) { Refuse 'LP_HOME is a root folder' }
if (-not (Test-Abs $Lpd)) { Refuse "LP_HOME is not an absolute path ($Lpd)" }
if (($Lpd -split '[\\/]') -contains '..' -or ($Lpd -split '[\\/]') -contains '.') { Refuse "LP_HOME must not contain . or .. parts ($Lpd)" }
# one spelling for every path (forward or back slashes, with or without a trailing one, compare equal below)
$HomeDir = [IO.Path]::GetFullPath($HomeDir).TrimEnd('\', '/')
$Lpd = [IO.Path]::GetFullPath($Lpd).TrimEnd('\', '/')
$HomeLp = Join-Path $HomeDir '.logicpacks'   # where install.ps1 always writes (it ignores LP_HOME)
$Cmp = if ($IsWin) { [StringComparer]::OrdinalIgnoreCase } else { [StringComparer]::Ordinal }
if ($Cmp.Equals($Lpd, $HomeDir)) { Refuse "LP_HOME is your home folder itself ($Lpd)" }
$Sep = [IO.Path]::DirectorySeparatorChar

$Removed = New-Object System.Collections.Generic.List[string]
$Kept = New-Object System.Collections.Generic.List[string]
$Errors = New-Object System.Collections.Generic.List[string]
$PathDone = New-Object System.Collections.Generic.List[string]
$Tool = New-Object System.Collections.Generic.List[string]
$Hints = New-Object System.Collections.Generic.List[string]
$Stopped = 'not running'
$LpClean = 'logicpacks not found'

# ---------------------------------------------------------------- purge confirm (before changing anything)
if ($Purge -and -not $Yes -and -not $DryRun) {
  $interactive = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
  if ($interactive) {
    $ans = Read-Host "This deletes $Lpd : your vault, keys, spaces, notes and chats too. Type purge to go ahead"
    if ($ans -ne 'purge') { JFail 3 'confirm' 'not confirmed: nothing changed' }
  } else {
    JFail 3 'confirm' '-Purge deletes your vault, keys, spaces and notes: re-run with -Purge -Yes (nothing was changed)'
  }
}

function Read-Native([string]$exe, [string[]]$argv) {
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { $o = @(& $exe @argv 2>$null); return @{ rc = $LASTEXITCODE; out = $o } } catch { return @{ rc = 1; out = @() } } finally { $ErrorActionPreference = $old }
}
function Find-Exe([string]$n) { $c = Get-Command $n -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1; if ($c) { return $c.Source }; return $null }
function Test-Under([string]$p, [string]$root) { return $p.StartsWith($root + $Sep, $(if ($IsWin) { 'OrdinalIgnoreCase' } else { 'Ordinal' })) }
function Test-Link($item) { return [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint) }

# Delete a file or folder tree without ever following a link or junction (Remove-Item -Recurse in Windows PowerShell 5.1
# follows directory links and empties their targets, PowerShell issue #621): links are deleted as links.
function Remove-Tree([string]$p) {
  $item = Get-Item -LiteralPath $p -Force
  if (Test-Link $item) {
    # a Windows junction / directory symlink is removed with a non-recursive directory delete; on macOS/Linux unlink it
    if ($item.PSIsContainer -and $IsWin) { [IO.Directory]::Delete($item.FullName, $false) } else { [IO.File]::Delete($item.FullName) }
    return
  }
  if ($item.PSIsContainer) {
    foreach ($c in @(Get-ChildItem -LiteralPath $item.FullName -Force)) { Remove-Tree $c.FullName }
    if ($IsWin -and ($item.Attributes -band [IO.FileAttributes]::ReadOnly)) { $item.Attributes = $item.Attributes -bxor [IO.FileAttributes]::ReadOnly }
    [IO.Directory]::Delete($item.FullName, $false)
  } else {
    if ($IsWin -and $item.IsReadOnly) { $item.IsReadOnly = $false }
    [IO.File]::Delete($item.FullName)
  }
}

# what exists before anything runs (logicpacks uninstall deletes some of it itself; it is still reported as removed)
$Pre = [System.Collections.Generic.HashSet[string]]::new($Cmp)
foreach ($n in $RemoveNames) { $q = Join-Path $Lpd $n; if (Test-Path -LiteralPath $q) { [void]$Pre.Add($q) } }

# uv, found now: logicpacks uninstall (step 2) deletes LP_HOME\uv, so a uv living there is copied aside first
$uv = Find-Exe 'uv'
if (-not $uv) {
  foreach ($d in @($Lpd, $HomeLp)) { foreach ($n in 'uv.exe', 'uv') { $c = Join-Path (Join-Path $d 'uv') $n; if (-not $uv -and (Test-Path -LiteralPath $c -PathType Leaf)) { $uv = $c } } }
}
$UvTmp = $null
if ($uv -and -not $DryRun -and ((Test-Under $uv $Lpd) -or (Test-Under $uv $HomeLp))) {
  $UvTmp = Join-Path ([IO.Path]::GetTempPath()) ('lpc-uninstall-' + [Guid]::NewGuid().ToString('N'))
  [void](New-Item -ItemType Directory -Path $UvTmp)
  $dst = Join-Path $UvTmp (Split-Path -Leaf $uv)
  Copy-Item -LiteralPath $uv -Destination $dst
  $uv = $dst
}

try {
# ---------------------------------------------------------------- 1. stop servers
$lpc = Find-Exe 'lpc'
if ($lpc) {
  if ($DryRun) { $Stopped = 'would run lpc stop --all' }
  elseif ((Read-Native $lpc @('stop', '--all', '--json')).rc -eq 0) { $Stopped = 'stopped (lpc stop --all)' }
  else { $Stopped = 'lpc stop --all failed (continuing)' }
}

# ---------------------------------------------------------------- 2. lp's own cleanup: keyd, logon task, MCP entries, skills
$lp = Find-Exe 'logicpacks'
if ($lp) {
  if ($DryRun) { $LpClean = 'would run logicpacks uninstall --yes' }
  else {
    $oldHome = $env:LP_HOME; $env:LP_HOME = $Lpd
    try { $r = (Read-Native $lp @('uninstall', '--yes')).rc } finally { $env:LP_HOME = $oldHome }
    if ($r -eq 0) { $LpClean = 'done (logicpacks uninstall --yes)' }
    else { $LpClean = 'logicpacks uninstall failed (continuing)'; $Errors.Add('logicpacks uninstall --yes failed; the steps below still ran') }
  }
}
foreach ($f in @('.codex\config.toml', '.config\opencode\opencode.json', '.cursor\mcp.json', '.gemini\settings.json', '.claude.json')) {
  $q = Join-Path $HomeDir ($f -replace '\\', [string]$Sep)
  if ((Test-Path -LiteralPath $q -PathType Leaf) -and (Select-String -LiteralPath $q -Pattern '"logicpacks"|mcp_servers\.logicpacks' -Quiet)) {
    if (-not ($DryRun -and $lp)) { $Hints.Add("remove the logicpacks MCP entry from $q") }
  }
}

# ---------------------------------------------------------------- 3. the tool install
if ($uv -and (@((Read-Native $uv @('tool', 'list')).out) -match '^logicpacks ')) {
  if ($DryRun -or (Read-Native $uv @('tool', 'uninstall', 'logicpacks')).rc -eq 0) { $Tool.Add('uv') } else { $Errors.Add('uv tool uninstall logicpacks failed') }
}
$pipx = Find-Exe 'pipx'
if ($pipx -and (@((Read-Native $pipx @('list', '--short')).out) -match '^logicpacks ')) {
  if ($DryRun -or (Read-Native $pipx @('uninstall', 'logicpacks')).rc -eq 0) { $Tool.Add('pipx') } else { $Errors.Add('pipx uninstall logicpacks failed') }
}
$scoop = Find-Exe 'scoop'
if ($scoop -and (@((Read-Native $scoop @('list')).out) -match '\blpc\b')) { $Hints.Add('scoop uninstall lpc') }
$choco = Find-Exe 'choco'
if ($choco) {
  foreach ($ln in @((Read-Native $choco @('list', '--local-only', '--limit-output')).out)) {
    if ([string]$ln -match '^(lpc|logicpacks)\|') { $Hints.Add("choco uninstall $($Matches[1])") }
  }
}
$winget = Find-Exe 'winget'
if ($winget -and (@((Read-Native $winget @('list', '--id', 'LogicPacks.lpc')).out) -match 'LogicPacks\.lpc')) { $Hints.Add('winget uninstall LogicPacks.lpc') }

# ---------------------------------------------------------------- 4. user PATH (Windows)
if ($IsWin -and -not $NoSys) {
  $drop = @((Join-Path $Lpd 'bin'), (Join-Path $HomeLp 'bin'))
  foreach ($d in @($Lpd, $HomeLp)) {
    $marker = Join-Path $d 'lpc-path-added.txt'
    if (Test-Path -LiteralPath $marker -PathType Leaf) { $drop += (Get-Content -Raw -LiteralPath $marker).Trim() }
  }
  $cur = [Environment]::GetEnvironmentVariable('Path', 'User')
  if ($cur) {
    $parts = @($cur -split ';')
    $keep = @($parts | Where-Object { $p = $_; $_ -and -not ($drop | Where-Object { $_ -and ($p.TrimEnd('\') -ieq $_.TrimEnd('\')) }) })
    $gone = @($parts | Where-Object { $_ -and ($keep -notcontains $_) })
    if ($gone.Count -gt 0) {
      if (-not $DryRun) { [Environment]::SetEnvironmentVariable('Path', ($keep -join ';'), 'User') }
      foreach ($g in $gone) { $PathDone.Add($g) }
    }
  }
}

# ---------------------------------------------------------------- 5. Explorer "Open with LogicPacks" (Windows)
if ($IsWin -and -not $NoSys) {
  $hkcu = [Microsoft.Win32.Registry]::CurrentUser
  foreach ($key in 'Software\Classes\Directory\shell\LogicPacks', 'Software\Classes\Directory\Background\shell\LogicPacks') {
    $k = $hkcu.OpenSubKey($key)
    if ($k) {
      $k.Close()
      try { if (-not $DryRun) { $hkcu.DeleteSubKeyTree($key) }; $Removed.Add("HKCU\$key") } catch { $Errors.Add("could not delete HKCU\${key}: $($_.Exception.Message)") }
    }
  }
}

# ---------------------------------------------------------------- 6. program parts and caches (never ws or hub)
function Remove-Exact([string]$p) {
  if (-not ((Test-Under $p $Lpd) -or (Test-Under $p $HomeLp))) { $Errors.Add("skipped unsafe path $p"); return }
  if (-not (Test-Path -LiteralPath $p)) { if ($Pre.Contains($p)) { $Removed.Add($p) }; return }
  try {
    if (-not $DryRun) { Remove-Tree $p }
    $Removed.Add($p)
  } catch { $Errors.Add("could not delete ${p}: $($_.Exception.Message)") }
}
if (Test-Path -LiteralPath $Lpd -PathType Container) { foreach ($n in $RemoveNames) { Remove-Exact (Join-Path $Lpd $n) } }
if (-not $Cmp.Equals($Lpd, $HomeLp) -and (Test-Path -LiteralPath $HomeLp -PathType Container)) {
  foreach ($n in $InstallerNames) { Remove-Exact (Join-Path $HomeLp $n) }
  if (Test-Path -LiteralPath (Join-Path (Join-Path $HomeLp 'uv') '.installed-by-lpc')) { Remove-Exact (Join-Path $HomeLp 'uv') }
}

# ---------------------------------------------------------------- 7. -Purge, or list what stays
if (Test-Path -LiteralPath $Lpd -PathType Container) {
  if ($Purge) {
    try { if (-not $DryRun) { Remove-Tree $Lpd }; $Removed.Add($Lpd) } catch { $Errors.Add("could not delete ${Lpd}: $($_.Exception.Message)") }
  } else {
    $gone = [System.Collections.Generic.HashSet[string]]::new($Cmp)
    foreach ($x in $Removed) { [void]$gone.Add($x) }
    foreach ($i in @(Get-ChildItem -Force -LiteralPath $Lpd | Sort-Object Name)) { $q = Join-Path $Lpd $i.Name; if (-not $gone.Contains($q)) { $Kept.Add($q) } }
  }
}
} finally {
  if ($UvTmp -and (Test-Path -LiteralPath $UvTmp)) { Remove-Tree $UvTmp }
}

# ---------------------------------------------------------------- summary
$rc = if ($Errors.Count -eq 0) { 0 } else { 1 }
if ($Json) {
  Out-Json ([ordered]@{ ok = ($rc -eq 0); purge = [bool]$Purge; dry_run = [bool]$DryRun; lp_home = $Lpd; stopped = $Stopped; lp_cleanup = $LpClean
    tool_removed = @($Tool); hints = @($Hints); path_cleaned = @($PathDone); removed = @($Removed); kept = @($Kept); errors = @($Errors) })
  exit $rc
}
$pre = if ($DryRun) { '(dry run, nothing changed) ' } else { '' }
Say "${pre}lpc servers: $Stopped"
Say "${pre}lp cleanup (keyd, MCP entries, skills): $LpClean"
if ($Tool.Count) { Say "${pre}removed the logicpacks tool via: $($Tool -join ' ')" } else { Say 'no uv/pipx install of logicpacks found' }
foreach ($x in $Hints) { Say "run yourself: $x" }
foreach ($x in $PathDone) { Say "${pre}removed from your user PATH: $x" }
foreach ($x in $Removed) { Say "${pre}deleted $x" }
if ($Kept.Count) { Say 'kept (your data; -Purge -Yes deletes it):'; foreach ($x in $Kept) { Say "  $x" } }
foreach ($x in $Errors) { Say "error: $x" }
exit $rc
