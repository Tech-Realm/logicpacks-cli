# lpc troubleshooting

Something in `lpc` does not work. Find the symptom below: each entry says what you see, why it happens and how to fix it.
Most problems show up in `lpc doctor` first, so start there:

```sh
lpc doctor          # one line per check: "ok" works, "--" is missing or not answering
lpc doctor --json   # the same as JSON: {"ok": true, "checks": [{"group": ..., "name": ..., "ok": ..., "detail": ...}], ...}
```

Each entry names the doctor line that detects it as `group / name` (the group header and the name in its row). Keys are
only ever reported as `set (env)`, `set (vault)` or `not set`: `lpc doctor` never prints a key, and neither should you when
you ask for help. Where an entry says "no doctor line", nothing in `lpc doctor` catches it yet.

A command stopped with an error message? Look the message up in [errors.md](errors.md): every message lpc can print, with
its exit code and the fix, generated from the code. The exit codes themselves are in [exit-codes.md](exit-codes.md).

Where things live: `~/.logicpacks` (or `LP_HOME`) holds `bin/<version>/` (the downloaded binaries), `run/` (one
`<hash>.json` per running server, its `.lock` and `.log`) and `ws/<hash>/` (server state). On Windows that is
`%USERPROFILE%\.logicpacks`.

## Install

### `lpc: command not found` after installing

- **Symptom:** the install finished, but `lpc` (or `lpc --version`) says command not found, or `'lpc' is not recognized`
  on Windows.
- **Cause:** the folder where pip, pipx or uv put the `lpc` script is not on your `PATH` (for example `~/.local/bin` on
  Linux and macOS, or the Python `Scripts` folder on Windows), or the shell was opened before the install changed `PATH`.
- **Fix:** open a new terminal first. If it still fails, run `pipx ensurepath` (or `uv tool update-shell`), then open a new
  terminal again. With plain pip, run `python -m lp.lpc.main --version` to confirm the package is there, and add the folder
  printed by `python -m site --user-base` (plus `/bin`, or `\Scripts` on Windows) to `PATH`.
- **Doctor:** no doctor line (`lpc doctor` cannot run while `lpc` is not found).

### pipx says the package is already installed, or installs an old version

- **Symptom:** `pipx install logicpacks` says it is already installed, or `lpc --version` shows an older version than
  the one you expected, or `lpc` is missing while `logicpacks` works.
- **Cause:** an older `logicpacks` from before `lpc` existed is installed in the pipx venv, or a second copy installed
  with pip shadows the pipx one on `PATH`.
- **Fix:** `pipx upgrade logicpacks` (or `pipx install --force logicpacks`). Check which copy runs with `which -a lpc`
  (`where.exe lpc` on Windows) and remove the extra one (`pip uninstall logicpacks` in that Python).
- **Doctor:** `system / platform` (shows which Python runs lpc).

### Python is too old

- **Symptom:** pip refuses with `requires a different Python` or `No matching distribution found for logicpacks`.
- **Cause:** `logicpacks` needs Python 3.9 or newer; the `python3` on your `PATH` is older.
- **Fix:** install a current Python (python.org, your package manager, or `uv python install 3.12`) and install with it:
  `pipx install --python python3.12 logicpacks` or `uv tool install logicpacks`.
- **Doctor:** `system / platform` (prints the Python version lpc runs on).

### Windows PowerShell blocks the install script

- **Symptom:** running the PowerShell install line fails with `running scripts is disabled on this system` or
  `cannot be loaded because running scripts is disabled`.
- **Cause:** the PowerShell execution policy (Restricted or AllSigned) blocks scripts.
- **Fix:** allow scripts for your user only, once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then run the
  install line again. To change nothing permanently, run it in a one-off shell:
  `powershell -ExecutionPolicy Bypass -NoProfile -Command "irm https://logicpacks.io/lp.ps1 | iex"`.
- **Doctor:** no doctor line (it happens before lpc is installed).

### macOS says the binary "cannot be opened" or "is damaged"

- **Symptom:** on macOS, `lpc code .` fails and a dialog says `lpws` cannot be opened because Apple cannot check it, or
  that it is damaged; or the server exits at once and its log is empty.
- **Cause:** a binary copied in by hand (from a browser download, or put in `LPC_BIN_DIR`) carries the
  `com.apple.quarantine` attribute, and Gatekeeper blocks it. Binaries lpc downloads itself are fetched without that flag.
- **Fix:** let lpc fetch the binaries (`lpc update`), or clear the flag on the file you placed yourself:
  `xattr -d com.apple.quarantine /path/to/lpws`. Do not turn Gatekeeper off.
- **Doctor:** `binaries / lpws` (and `binaries / m70`): shows the path in use; the server log named in the error says why it
  stopped.

### `sha256 does not match the manifest`

- **Symptom:** the first `lpc code .` or `lpc update` stops with
  `refused lpws: sha256 does not match the manifest (download tampered or broken); nothing installed`, or
  `refused lpws: N bytes, the manifest says M`.
- **Cause:** the download was cut short or changed on the way (a proxy that rewrites downloads, antivirus, a broken
  mirror). lpc checks size and sha256 of every binary against the release manifest and keeps nothing that does not match.
- **Fix:** run the command again (a cut download fixes itself). If it repeats, your network changes the file: try another
  network, or ask your admin to let `github.com` and `objects.githubusercontent.com` through unchanged. Never bypass the
  check; nothing broken was installed.
- **Doctor:** `binaries / lpws` says `sha256 changed since install: run lpc update` when a cached binary changed later.

## Binary download

### Offline on the first run

- **Symptom:** `lpc code .` says `cannot read the binaries manifest https://github.com/...: <urlopen error ...>`.
- **Cause:** the first run downloads the native binaries (`lpws`, later `m70` and `cloudflared`) once; with no network
  there is nothing to run yet. After that first download lpc works offline.
- **Fix:** connect once and run `lpc update` (or any folder command). To work fully offline, copy a binaries folder from
  another computer with the same OS and CPU and point lpc at it: `LPC_BIN_DIR=/path/to/folder lpc code .`.
- **Doctor:** `binaries / lpws` says `not installed (lpc fetches it on first use)`.

### Behind a proxy

- **Symptom:** downloads time out or fail with `cannot download ...` on a work network, while the browser works.
- **Cause:** your network only allows traffic through an HTTP proxy, and lpc does not know about it.
- **Fix:** lpc uses the standard proxy variables. Set them in the shell first:
  `export HTTPS_PROXY=http://proxy.example:8080` (PowerShell: `$env:HTTPS_PROXY="http://proxy.example:8080"`), then run
  `lpc update`. Keep `NO_PROXY=127.0.0.1,localhost` so lpc can still talk to its own local servers.
- **Doctor:** no doctor line (the download error names the URL that failed).

### GitHub rate limit or 403 on download

- **Symptom:** `cannot read the binaries manifest ...: HTTP Error 403` or `HTTP Error 429`.
- **Cause:** binaries come from GitHub Releases (`Tech-Realm/logicpacks-cli`). Shared office or cloud IPs can hit
  GitHub's anonymous download limits.
- **Fix:** wait a few minutes and retry, or download once on another network. A staging or mirrored manifest can be used
  with `LPC_MANIFEST_URL=<url or file path>`; the sha256 check still applies to every file it lists.
- **Doctor:** no doctor line.

### The binary cache at `~/.logicpacks/bin`

- **Symptom:** lpc keeps using an old binary, or a binary went missing, or the disk filled up with old versions.
- **Cause:** binaries are cached per version in `~/.logicpacks/bin/<version>/`, and `bin/current.json` records which
  ones are in use. Running servers keep the binary they started with.
- **Fix:** `lpc update` installs the newest binaries and rechecks them; then `lpc stop --all` so the next open starts the
  new binary. Old version folders under `~/.logicpacks/bin/` that `current.json` no longer lists can be deleted by hand.
  `LPC_BIN_VERSION=<version>` pins one version for testing.
- **Doctor:** `binaries / version` (the version in use) and `binaries / lpws` (`missing (<path>)` when the file is gone).

## Ports and lockfiles

### A second `lpc code .` opens the same workspace

- **Symptom:** you run `lpc code .` again and get the same port, with `(reused in N ms)`.
- **Cause:** by design: one server per folder and kind. The second run finds `~/.logicpacks/run/<hash>.json`, checks that
  the pid is alive and `/healthz` answers, and gives you a fresh one-time link to the same server.
- **Fix:** nothing to fix. To start fresh, run `lpc stop` in that folder, then open it again.
- **Doctor:** `servers / code <folder>` (one line per running server: pid and port).

### `another lpc is starting this server (lock ...)`

- **Symptom:** a folder command waits about 15 seconds, then fails with
  `another lpc is starting this server (lock ~/.logicpacks/run/<hash>.lock)`.
- **Cause:** another lpc run is starting the same folder right now, or a crashed run left its lock. A lock is treated as
  stale after 30 seconds or when the pid written in it is gone, and is then broken by the next run.
- **Fix:** wait a moment and run the command again. If it keeps failing, check that no other lpc is starting
  (`lpc doctor`), then delete that one `.lock` file named in the error.
- **Doctor:** no doctor line for locks.

### A server is listed but does not answer

- **Symptom:** the browser cannot connect to the link, or `lpc doctor` shows a server row marked `--` with
  `(not answering; lpc stop cleans it)`.
- **Cause:** the server crashed or the computer slept and its pid was reused, leaving its `run/<hash>.json` behind. The
  next folder command replaces a server that is alive but not answering by itself.
- **Fix:** run the folder command again, or clean every leftover at once with `lpc stop --all` (it also removes the files
  of servers that are already gone, even when it prints `nothing running`). The server log is
  `~/.logicpacks/run/<hash>.log`.
- **Doctor:** `servers / <kind> <folder>` marked `--`.

### `lpc stop --all`

- **Symptom:** you want every local server gone (before an update, or to free memory).
- **Cause:** servers keep running in the background after the terminal closes, until stopped or the computer shuts down.
- **Fix:** `lpc stop` stops this folder's servers, `lpc stop DIR` another folder's, `lpc stop --kind code` one kind, and
  `lpc stop --all` every server on the computer. Only lpc's own server pids are stopped.
- **Doctor:** `servers / <kind> <folder>` lists what is running.

### lpc cannot listen on localhost

- **Symptom:** starting fails with `did not answer on port N`, or `exited (code ...) before it was ready`.
- **Cause:** a firewall or security tool blocks programs from listening on `127.0.0.1`, or the binary crashed on start.
- **Fix:** allow `lpws` to listen on localhost in your firewall (only `127.0.0.1` is used, nothing is exposed to the
  network), then read the log named in the error.
- **Doctor:** `ports / 127.0.0.1` says `cannot listen: <reason>`.

## Browser not opening

### Run with `--no-open`

- **Symptom:** the link prints but no browser opens, or a browser opens on the wrong machine or profile.
- **Cause:** lpc asks the OS to open the default browser (`open`, `xdg-open` or the Windows default). With no desktop, or
  no default browser set, nothing happens.
- **Fix:** add `--no-open` (or set `LPC_NO_BROWSER=1`) and open the printed link yourself. The link holds a one-time
  pair token: run the command again for a fresh one. `--json` prints the link as `url` for scripts and agents.
- **Doctor:** no doctor line.

### WSL

- **Symptom:** inside WSL, `lpc code .` prints the link but no Windows browser opens.
- **Cause:** WSL has no Linux desktop; `xdg-open` is often missing or not connected to the Windows browser.
- **Fix:** use `--no-open` and paste the link into a Windows browser: WSL forwards `127.0.0.1` ports to Windows by
  default. Or install `wslu` so `xdg-open` hands links to Windows (`sudo apt install wslu`).
- **Doctor:** `system / platform` shows `linux-x64` inside WSL.

### Over SSH

- **Symptom:** you run lpc on a remote machine over SSH and the link points at `127.0.0.1` on that machine.
- **Cause:** lpc servers listen on `127.0.0.1` only, so they are not reachable from your laptop directly.
- **Fix:** forward the port: `ssh -L 8765:127.0.0.1:<port> you@host`, run `lpc code . --no-open` there, and open the
  printed link with `127.0.0.1:8765` in place of `127.0.0.1:<port>`. To share with someone else, use `lpc share` instead.
- **Doctor:** `servers / code <folder>` shows the port to forward.

## AI keys

### The agent says there is no AI provider

- **Symptom:** the agent or `lpc gen` says no provider or key is set up.
- **Cause:** AI works with your own keys (OpenAI, Anthropic, OpenRouter, Gemini) or local models, and LogicPacks credits
  only when you are signed in and the LogicPacks API answers. None of these is there.
- **Fix:** add your own key to the local vault (`logicpacks key add OPENAI_API_KEY`) or set it in the environment, or sign
  in with `lpc login` to use credits. Keys stay on your computer and are never printed.
- **Doctor:** `keys / OPENAI_API_KEY`, `keys / ANTHROPIC_API_KEY`, `keys / OPENROUTER_API_KEY`, `keys / GEMINI_API_KEY`
  (each says `set (env)`, `set (vault)` or `not set`).

### A key is set in the shell but lpc does not see it

- **Symptom:** `echo $OPENAI_API_KEY` works in one terminal, but `lpc doctor` says `not set`.
- **Cause:** the variable was exported in another terminal or a profile file that this shell did not read, or the
  server was started before you set it (running servers keep the environment they started with).
- **Fix:** store it in the vault instead (`logicpacks key add OPENAI_API_KEY`), which every terminal sees, then
  `lpc stop` and open the folder again.
- **Doctor:** `keys / <NAME>`.

### Ollama or LM Studio is not running

- **Symptom:** local models do not show up, or calls fail with `connection refused` on `127.0.0.1:11434` or
  `127.0.0.1:1234`.
- **Cause:** the local model server is not started, or listens on another port.
- **Fix:** start it: `ollama serve` (and `ollama pull <model>` once), or in LM Studio open the Developer tab and start the
  server on port 1234. Then open the folder again.
- **Doctor:** `local ai / ollama` (127.0.0.1:11434) and `local ai / lm studio` (127.0.0.1:1234).

## LogicPacks API not answering

### lpc says the API is not answering

- **Symptom:** `lpc doctor` shows `api` marked `--` with `not answering: own keys and local models only`; credits do not
  show in the page; `lpc share` prints a temporary link.
- **Cause:** the LogicPacks API (sign-in, credits, gateway, share links) cannot be reached: you are offline, a firewall
  blocks it, or it is down for maintenance. lpc checks it in the background (at most every 5 minutes) and never waits
  for it on the fast path.
- **Fix:** nothing breaks. Still working: `lpc .`, `lpc code .`, `lpc creative .` with your own keys, the terminal,
  Jupyter and Python, local models, `lpc stop`, `lpc update` (it uses GitHub, not the API), `lpc deploy` with your own
  wrangler login, `lpc push` with your own git login, and `lpc share` with a temporary link. Credits, LogicPacks
  sign-in and links on our domain come back by themselves when the API answers again; `lpc doctor` checks it right away.
- **Doctor:** `logicpacks / api` (`answers: credits on` or `not answering: own keys and local models only`).

### Credits are not used

- **Symptom:** `lpc doctor` shows `signed in` as `--`, or the API answers but generation still asks for your own key.
- **Cause:** this computer has no LogicPacks key yet (no `lpc login`, and no `LOGICPACKS_API_KEY`).
- **Fix:** run `lpc login` (it opens the browser; on a machine with no browser it shows a code to approve from another
  device). For scripts and CI, set `LOGICPACKS_API_KEY` in the environment instead.
- **Doctor:** `logicpacks / signed in` and `keys / LOGICPACKS_API_KEY`.

### Pointing lpc at another API

- **Symptom:** you test against a staging API, or want lpc to stop probing the API altogether.
- **Cause:** lpc probes `https://api.logicpacks.io/v1/health` unless told otherwise.
- **Fix:** `LPC_API_BASE=<url>` uses another API; `LPC_API_OFF=1` treats the API as down (no network probe at all).
- **Doctor:** `logicpacks / api` shows the base URL it checked.

## GPU leftovers

### A rented GPU is still running (and costing money)

- **Symptom:** you closed the terminal of `lpc gpu`, or your laptop slept, and the provider still bills a machine.
- **Cause:** a rented GPU runs at the provider, not on your laptop: closing the window does not stop it. On a normal exit
  `lpc gpu` asks whether to stop it and shows the cost so far; a lost connection skips that question.
- **Fix:** list your machines with `logicpacks machine ls` and stop one with `logicpacks gpu stop <id>` (or
  `logicpacks machine down <id>`). Every box also carries a guard that destroys it at its hour limit or when idle, and
  the daily spend cap (`logicpacks machine config daily_cap_usd <usd>`) limits the damage. Check the provider's console
  if in doubt.
- **Doctor:** `keys / VAST_API_KEY` (the provider key is there); no doctor line lists rented machines.

## Share links

### `lpc share` gives a trycloudflare.com link

- **Symptom:** the link is `https://<words>.trycloudflare.com` with the note
  `temporary link (trycloudflare), our own links come back when LogicPacks API is online`.
- **Cause:** links on our domain (`https://<name>-lpc.<LogicPacks share domain>`) are minted through the LogicPacks API. When it does not
  answer, lpc falls back to a Cloudflare quick tunnel, which works but changes on every run.
- **Fix:** use the temporary link as it is, or share on your own domain with `lpc share --domain app.example.com` after
  `lpc connect cloudflare`. Our own links come back when `lpc doctor` shows the API answering.
- **Doctor:** `logicpacks / api` and `binaries / cloudflared`.

### The share link does not load on a corporate network

- **Symptom:** `lpc share` hangs before printing a link, or the link never loads.
- **Cause:** `cloudflared` needs outbound access to Cloudflare's edge (port 7844 over QUIC/UDP or TCP, or 443). Corporate
  firewalls and some VPNs block it.
- **Fix:** try another network or turn off the VPN; ask your admin to allow outbound traffic to Cloudflare Tunnel
  (`region1.v2.argotunnel.com`, `region2.v2.argotunnel.com`, port 7844). The viewer of the link only needs normal HTTPS.
- **Doctor:** `binaries / cloudflared` (installed or on PATH); no doctor line tests the tunnel itself.

## Windows specifics

### Defender or SmartScreen blocks or deletes a binary

- **Symptom:** `lpws.exe` vanishes from `%USERPROFILE%\.logicpacks\bin\<version>\`, or Windows shows
  `Windows protected your PC`, or starting fails right after the download.
- **Cause:** a new, rarely seen binary can trigger Defender or SmartScreen.
- **Fix:** run `lpc update` to fetch and recheck it; if Defender quarantined it, restore it from Windows Security >
  Protection history, or add `%USERPROFILE%\.logicpacks\bin` as an exclusion. The sha256 check tells you the file is the
  released one.
- **Doctor:** `binaries / lpws` (`missing (<path>)` when it was removed).

### Paths longer than 260 characters

- **Symptom:** opening a deep folder, or a project with deep `node_modules`, fails with `The filename or extension is too
  long` or `path not found`.
- **Cause:** Windows limits paths to 260 characters unless long paths are enabled.
- **Fix:** enable long paths once (admin PowerShell):
  `New-ItemProperty -Path HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem -Name LongPathsEnabled -Value 1 -PropertyType DWORD -Force`,
  and `git config --global core.longpaths true`. Or move the project to a shorter path like `C:\src\app`.
- **Doctor:** no doctor line.

### The terminal tile is blank or garbled

- **Symptom:** the Terminal tile opens but shows nothing, or colors and line wrapping are broken.
- **Cause:** the terminal on Windows runs through ConPTY, which needs Windows 10 version 1809 or newer; older builds or a
  shell that fails to start leave it blank.
- **Fix:** update Windows (`winver` shows the build), and check that `powershell.exe` or `pwsh.exe` starts on its own.
  Then `lpc stop` and open the folder again.
- **Doctor:** `system / platform` shows `windows-x64` or `windows-arm64`.

## Still stuck

Run `lpc doctor --json` and the failing command with `--json`, and share both along with the server log from
`~/.logicpacks/run/` when you ask for help. None of them contain keys.
