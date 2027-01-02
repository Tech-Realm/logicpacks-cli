# lpc quick start: macOS

Works on Apple silicon and Intel Macs. No sudo, no account, no API key.

## 1. Install

```sh
curl -fsSL https://logicpacks.io/install.sh | sh
```

The installer uses (or fetches) uv, installs the `logicpacks` package from PyPI with its own Python, puts `lpc` on your
PATH and tries to download the native parts for this Mac (SHA-256 checked) into `~/.logicpacks/bin`; when it cannot, lpc
fetches them on first use. Running it again updates lpc.
Open a new terminal afterwards so the PATH change is picked up.

Already use pipx or uv? Either one works too:

```sh
pipx install logicpacks
uv tool install logicpacks
```

Homebrew (`brew install tech-realm/tap/lpc`) is planned. Check with `lpc doctor`.

## 2. First run in a folder

```sh
cd ~/projects/my-app
lpc .
```

The first run sets the folder up (`.logicpacks/`, `PACK.md`, an `AGENTS.md` block, a `CLAUDE.md` pointer and `.gitignore` lines) and opens the hub in your browser:
Multiplayer Coding, Creative Studio, Terminal, Jupyter, Python. `lpc code .` opens the code workspace directly.

## 3. Sign in (optional)

```sh
lpc login
```

Opens logicpacks.io in your browser; click Allow and lpc finishes by itself. Signed in, `lpc gen` and `lpc gpu` run on
your LogicPacks credits. Without it, lpc uses your own keys (for example `OPENAI_API_KEY`). Over ssh: `lpc login --no-open`.

## 4. First gen

```sh
lpc gen image "a red fox in snow"
```

The picture is saved under `creative/images/` in the folder. `lpc gen video "waves at dusk"` makes a video.

## 5. Stop

```sh
lpc stop
```

Stops this folder's servers. `lpc stop --all` stops every lpc server on this Mac.

## 6. Uninstall

```sh
curl -fsSL https://logicpacks.io/install.sh | sh -s -- --uninstall
```

Installed with pipx or uv: `pipx uninstall logicpacks` or `uv tool uninstall logicpacks`. Your keys and settings stay in
`~/.logicpacks` until you delete that folder yourself.

More: [docs index](README.md), [troubleshooting](troubleshooting.md).
