# Install lpc with a package manager (draft)

Draft: this page lists every way to install lpc, including the system packages that are still on their way. A way marked
**coming** is not published yet: use the one-line installer or pipx until it is. Every way installs the same thing:
the `logicpacks` package with the `lpc` and `logicpacks` commands.

## Available now

| system | command | status |
|---|---|---|
| macOS, Linux | `curl -fsSL https://logicpacks.io/install.sh \| sh` | published |
| Windows (PowerShell) | `irm https://logicpacks.io/install.ps1 \| iex` | published |
| any (pipx) | `pipx install logicpacks` | published |
| any (uv) | `uv tool install logicpacks` | published |
| macOS, Linux (Homebrew) | `brew install tech-realm/tap/lpc` | published |

Quick starts: [macOS](quickstart-mac.md), [Linux](quickstart-linux.md), [Windows](quickstart-windows.md).

## System packages

| system | package | command once published | status |
|---|---|---|---|
| Debian, Ubuntu (`.deb`, apt) | `logicpacks` | `sudo apt install logicpacks` | coming |
| Fedora, RHEL, Rocky (`.rpm`, dnf) | `logicpacks` | `sudo dnf install logicpacks` | coming |
| Alpine (`.apk`, apk) | `logicpacks` | `sudo apk add logicpacks` | coming |
| Arch (AUR) | `logicpacks`, `logicpacks-bin` | `yay -S logicpacks` | coming |
| Nix | `logicpacks` | `nix run 'github:Tech-Realm/logicpacks-cli?dir=install/distros/nix'` | coming |
| Snap | `lpc` | `sudo snap install lpc --classic` | coming |
| Windows (Scoop) | `lpc` | `scoop install lpc` | coming |
| Windows (winget) | `TechRealm.LogicPacks` | `winget install TechRealm.LogicPacks` | coming |
| Windows (Chocolatey) | `lpc` | `choco install lpc` | coming |

The apt and dnf lines will need the LogicPacks package repository added first; this page will give those steps when
the repositories are live.

## What the system packages do

- They install the same `logicpacks` package as pipx, with the `lpc` and `logicpacks` commands, the man page
  (`man lpc`) and shell completions for bash, zsh and fish.
- On Linux another command is also called `lpc`: the CUPS printer tool (`/usr/sbin/lpc` on Debian and Ubuntu,
  `/usr/bin/lpc` on Fedora and Arch). The deb, rpm and AUR packages put LogicPacks' `lpc` in `/usr/lib/logicpacks/bin`
  and put that folder first on PATH for normal users, and say so when the printer tool still comes first. The deb
  also keeps `/usr/bin/lpc` (the printer tool is in `/usr/sbin` on Debian); the rpm and AUR packages leave
  `/usr/bin/lpc` to CUPS. Details and
  fixes: [name-clash.md](name-clash.md).
- The native parts (the workspace server, Creative Studio, the Mail server) come the same way as with every other
  install: lpc downloads them for your system, SHA-256 checked, into `~/.logicpacks/bin` on first use, or now with
  `lpc update`.
- Updates of lpc itself come from the package manager (`sudo apt upgrade`, `sudo dnf upgrade`, `brew upgrade lpc`, ...).

## Uninstall

| installed with | remove with |
|---|---|
| install.sh | `curl -fsSL https://logicpacks.io/install.sh \| sh -s -- --uninstall` |
| install.ps1 | `$env:LPC_UNINSTALL=1; irm https://logicpacks.io/install.ps1 \| iex` |
| pipx, uv | `pipx uninstall logicpacks`, `uv tool uninstall logicpacks` |
| Homebrew | `brew uninstall lpc` |
| apt, dnf, AUR, snap, Scoop, winget, Chocolatey | that package manager's remove command |

Your keys and settings in `~/.logicpacks` (Windows: `%USERPROFILE%\.logicpacks`) stay until you delete that folder
yourself.

More: [docs index](README.md), [troubleshooting](troubleshooting.md).
