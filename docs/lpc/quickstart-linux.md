# lpc quick start: Linux

Ubuntu, Debian, Fedora, Arch and most other distributions, x86_64 and arm64. No sudo for lpc itself, no account, no API key.

## 1. Install

The installer needs `curl`. Most systems have it; if not:

| distribution | get curl |
|---|---|
| Ubuntu, Debian | `sudo apt install -y curl` |
| Fedora | `sudo dnf install -y curl` |
| Arch | `sudo pacman -S --needed curl` |

Then, on every distribution:

```sh
curl -fsSL https://logicpacks.io/install.sh | sh
```

It uses (or fetches) uv, installs the `logicpacks` package from PyPI with its own Python, adds uv's tool folder
(usually `~/.local/bin`) to your PATH and tries to download the native parts (SHA-256 checked) into `~/.logicpacks/bin`;
when it cannot, lpc fetches them on first use. Running it again updates lpc. Open a new terminal afterwards.

Fallback with pipx (`sudo apt install pipx`, `sudo dnf install pipx`, `sudo pacman -S python-pipx`) or uv:

```sh
pipx install logicpacks
uv tool install logicpacks
```

Homebrew on Linux works too (`brew install tech-realm/tap/lpc`); deb, rpm, AUR, Nix and snap packages are
coming: [install-linux-packages.md](install-linux-packages.md). Check with `lpc doctor`.

## 2. First run in a folder

```sh
cd ~/projects/my-app
lpc .
```

The first run sets the folder up (`.logicpacks/`, `PACK.md`, an `AGENTS.md` block, a `CLAUDE.md` pointer and `.gitignore` lines) and opens the hub in your browser. On a server
without a desktop, `lpc . --no-open` prints the local link instead.

## 3. Sign in (optional)

```sh
lpc login
```

Opens logicpacks.io in your browser; click Allow. Headless or over ssh: `lpc login --no-open` prints a link and a code to
approve on any device. Signed in, `lpc gen` and `lpc gpu` use your LogicPacks credits; without it, your own keys.

## 4. First gen

```sh
lpc gen image "a red fox in snow"
```

Saved under `creative/images/` in the folder.

## 5. Stop

```sh
lpc stop
```

`lpc stop --all` stops every lpc server on this computer.

## 6. Uninstall

```sh
curl -fsSL https://logicpacks.io/install.sh | sh -s -- --uninstall
```

Installed with pipx or uv: `pipx uninstall logicpacks` or `uv tool uninstall logicpacks`. `~/.logicpacks` (keys, settings)
stays until you delete it yourself.

## All docs

<!-- all-docs: generated from README.md by docs/lpc/tools/quickstart_links.py --write -->
- [Index](README.md)
- Start here: [quickstart-mac](quickstart-mac.md), [quickstart-linux](quickstart-linux.md), [quickstart-windows](quickstart-windows.md), [install-linux-packages](install-linux-packages.md), [migrate](migrate.md)
- Commands: [hub](hub.md), [code](code.md), [creative](creative.md), [gen](gen.md), [gpu](gpu.md), [deploy](deploy.md), [push](push.md), [share](share.md), [connect](connect.md), [mail](mail.md), [approve](approve.md), [approvals](approvals.md), [login](login.md), [whoami](whoami.md), [credits](credits.md), [logout](logout.md), [init](init.md), [spaces](spaces.md), [note](note.md), [doctor](doctor.md), [update](update.md), [stop](stop.md), [version](version.md), [agent-help](agent-help.md), [keys](keys.md), [tool](tool.md), [agents/README](agents/README.md)
- Reference: [exit-codes](exit-codes.md), [errors](errors.md), [env](env.md), [for-agents](for-agents.md), [security](security.md), [name-clash](name-clash.md), [llms-full](llms-full.md)
- More: [troubleshooting](troubleshooting.md), [sdk-cookbook](sdk-cookbook.md)
- Every page: [SDK-PARITY](SDK-PARITY.md), [jupyter-csp](jupyter-csp.md)
<!-- /all-docs -->
