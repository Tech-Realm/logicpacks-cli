# lpc quick start: Windows

Windows 10 and 11, PowerShell 5.1 or 7. No admin, no account, no API key.

## 1. Install

In PowerShell:

```powershell
irm https://logicpacks.io/install.ps1 | iex
```

The installer uses (or fetches) uv, installs the `logicpacks` package from PyPI with its own Python, adds uv's tool folder
(usually `%USERPROFILE%\.local\bin`) to your user PATH and tries to download the native parts (SHA-256 checked) into
`%USERPROFILE%\.logicpacks\bin`; when it cannot, lpc fetches them on first use. Running it again updates lpc. Open a new PowerShell window afterwards.

Already use pipx or uv:

```powershell
pipx install logicpacks
uv tool install logicpacks
```

winget (`winget install LogicPacks.lpc`) and scoop (`scoop install lpc`) are planned; this page will list them once those
manifests land. Check with `lpc doctor`.

## 2. First run in a folder

```powershell
cd $HOME\projects\my-app
lpc .
```

The first run sets the folder up (`.logicpacks\`, `PACK.md`, an `AGENTS.md` block, a `CLAUDE.md` pointer and `.gitignore`
lines) and opens the hub in your browser.

## 3. Sign in (optional)

```powershell
lpc login
```

Opens logicpacks.io in your browser; click Allow. Signed in, `lpc gen` and `lpc gpu` use your LogicPacks credits;
without it, your own keys (for example `$env:OPENAI_API_KEY`).

## 4. First gen

```powershell
lpc gen image "a red fox in snow"
```

Saved under `creative\images\` in the folder.

## 5. Stop

```powershell
lpc stop
```

`lpc stop --all` stops every lpc server on this computer.

## 6. Uninstall

```powershell
$env:LPC_UNINSTALL=1; irm https://logicpacks.io/install.ps1 | iex
```

Installed with pipx or uv: `pipx uninstall logicpacks` or `uv tool uninstall logicpacks`. Your keys and settings in
`%USERPROFILE%\.logicpacks` stay until you delete that folder yourself.

More: [docs index](README.md), [troubleshooting](troubleshooting.md).
