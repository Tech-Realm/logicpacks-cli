<#
.SYNOPSIS
  Adds (or removes) "Open with LogicPacks" to the Explorer right-click menu of folders, for this Windows user only.

.DESCRIPTION
  Writes per-user keys under HKCU\Software\Classes (no admin rights needed):
    Directory\shell\LogicPacks               right-click on a folder
    Directory\Background\shell\LogicPacks    right-click on the empty area inside an open folder
  Each runs lpc.exe with the folder, using the full path of lpc.exe so it works even when Explorer's PATH is old.
  Windows 11 lists the entry under "Show more options".

.PARAMETER LpcPath
  Full path to lpc.exe. Default: found on PATH, then in the usual pip / uv install folders.

.PARAMETER Uninstall
  Remove the entries instead.

.PARAMETER DryRun
  Print what would be written or removed, change nothing.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install-context-menu.ps1
  powershell -ExecutionPolicy Bypass -File install-context-menu.ps1 -Uninstall

  Exit codes: 0 done, 1 lpc.exe not found, 2 bad arguments.
#>
[CmdletBinding()]
param(
    [string]$LpcPath = "",
    [switch]$Uninstall,
    [switch]$DryRun
)
$ErrorActionPreference = "Stop"

$MenuText = "Open with LogicPacks"
$DirKey = "Software\Classes\Directory\shell\LogicPacks"
$BgKey = "Software\Classes\Directory\Background\shell\LogicPacks"
# {0} = full path to lpc.exe. "%V\." on the background entry keeps a drive root (C:\) from ending in \" (an escaped
# quote to Windows); lpc turns C:\foo\. back into C:\foo. tests/test_os_integrations.py reads these two lines.
$DirCommand = '"{0}" "%V"'
$BgCommand = '"{0}" "%V\."'

function Find-Lpc {
    $cmd = Get-Command "lpc.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    $places = @()
    if ($env:USERPROFILE) { $places += Join-Path $env:USERPROFILE ".local\bin\lpc.exe" }        # uv tool / pipx
    foreach ($root in @($env:APPDATA, $env:LOCALAPPDATA)) {
        if (-not $root) { continue }
        $places += Get-ChildItem -Path (Join-Path $root "Python\Python3*\Scripts\lpc.exe") -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName }
        $places += Get-ChildItem -Path (Join-Path $root "Programs\Python\Python3*\Scripts\lpc.exe") -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName }
    }
    foreach ($p in $places) { if ($p -and (Test-Path -LiteralPath $p -PathType Leaf)) { return $p } }
    return $null
}

function Remove-Entry([string]$key) {
    if ($DryRun) { Write-Output "would remove HKCU\$key"; return }
    $hkcu = [Microsoft.Win32.Registry]::CurrentUser
    if ($hkcu.OpenSubKey($key)) { $hkcu.DeleteSubKeyTree($key) ; Write-Output "removed HKCU\$key" }
}

function Set-Entry([string]$key, [string]$command, [string]$icon) {
    if ($DryRun) { Write-Output "would write HKCU\$key\command = $command"; return }
    $hkcu = [Microsoft.Win32.Registry]::CurrentUser
    $k = $hkcu.CreateSubKey($key)
    $k.SetValue("", $MenuText)
    $k.SetValue("Icon", $icon)
    $k.Close()
    $c = $hkcu.CreateSubKey("$key\command")
    $c.SetValue("", $command)
    $c.Close()
    Write-Output "wrote HKCU\$key"
}

if ($Uninstall) {
    Remove-Entry $DirKey
    Remove-Entry $BgKey
    exit 0
}

if (-not $LpcPath) { $LpcPath = Find-Lpc }
if (-not $LpcPath -or -not (Test-Path -LiteralPath $LpcPath -PathType Leaf)) {
    [Console]::Error.WriteLine("lpc.exe was not found. Install it first: pip install logicpacks (or pass -LpcPath C:\path\to\lpc.exe)")
    exit 1
}
$LpcPath = (Resolve-Path -LiteralPath $LpcPath).Path
if ($LpcPath.Contains('"')) {
    [Console]::Error.WriteLine("lpc.exe path must not contain a double quote: $LpcPath")
    exit 2
}

Set-Entry $DirKey ($DirCommand -f $LpcPath) "$LpcPath,0"
Set-Entry $BgKey ($BgCommand -f $LpcPath) "$LpcPath,0"
Write-Output "Right-click a folder in Explorer: $MenuText. Remove: install-context-menu.ps1 -Uninstall"
exit 0
