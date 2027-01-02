# lpc gpu

Rent a GPU with your own provider account, get a terminal on it (or your folder, a note for agents, or the whole
workspace), and stop it when you are done.

## Synopsis

```sh
lpc gpu [GPU] [--provider NAME] [--max-price USD] [--hours H] [--idle MIN | --no-idle-stop]
              [--image pytorch|cuda|base|IMAGE] [--disk GB] [--yes] [--open] [--keep] [--json] [-- COMMAND...]
              [--terminal | --sync | --note | --move] [--with-secrets PATH...] [--bring-back | --no-bring-back]
lpc gpu ls [--all] [--json]
lpc gpu prices [GPU] [--provider NAME] [--json]
lpc gpu ssh ID [--ask-stop]
lpc gpu sync ID [--push | --pull] [--json]
lpc gpu stop ID | --all [--json]
lpc connect vast
```

Status: `lpc gpu` is built and on its way into `lpc`. In a build where it has not landed yet, `lpc gpu` says so and
exits 10 `unsupported` (with `--json`: `{"ok": false, "error": {"code": "unsupported", ...}, "exit_code": 10}`). Parts
marked planned below are not built yet.

`--json`, `--yes`, `--no-input` and `--no-open` are lpc's global flags: they work on every command, in any position.
Agents can set them once as environment variables instead: `LPC_JSON=1`, `LPC_YES=1`, `LPC_NO_INPUT=1`,
`LPC_NO_BROWSER=1`. `--json` also means no prompts.

Renting a GPU costs money for every minute it runs, until it is stopped. Read [Safety](#safety-stop-to-stop-paying).

## The RTX4090 flow

```sh
lpc gpu RTX4090
```

1. Offers. `lpc gpu` asks every provider you have set up for the cheapest reliable offer for that card under your price
   limit.
2. Price and one confirm. It shows the card, the provider, the price per hour, where it is, and the most it can cost if it
   runs until its deadline. Then it asks `Rent it? [Y/n]`. Answer `n` and nothing is rented.
3. Rent. It rents the offer (if someone else just took it, the next one is tried) and shows one live status line: the
   provider's state, the time so far and the cost so far.
4. What goes on the GPU. When ssh answers, it asks `What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove`.
   Enter means the terminal. See [What goes on the GPU](#what-goes-on-the-gpu) for the other three.
5. Terminal. An interactive terminal opens on the GPU. Ctrl-C goes to the remote shell, not to `lpc`.
   Leave with Ctrl-D or `exit`.
6. On exit it asks `Stop the GPU? (cost so far $...) [Y/n]`. Stop is the default: press Enter and it is stopped, and you
   see how long it ran and what it cost. Answer `n` and it keeps running: you get the commands to come back
   (`lpc gpu ssh ID`) and to stop it (`lpc gpu stop ID`), and when it will stop by itself.

Card names: `RTX4090`, `4090`, `3090`, `A100`, `H100` and so on. `lpc gpu` with no card (or `any`) takes the cheapest card
on offer.

### In the hub: --open

```sh
lpc gpu RTX4090 --open
```

Rents the same way, then hands the machine to the hub (`lpc .`) instead of this terminal: the Terminal tile opens on the GPU
and asks "Stop the GPU?" when its terminal ends. If the hub is not running, start it with `lpc .`. A machine that is never
opened there still stops by itself after its idle time.

## Options

| option | what it does | status |
|---|---|---|
| `GPU` | the card, for example `RTX4090`; `any` (the default) takes the cheapest | built |
| `--provider NAME` | `vast`, `runpod`, `lambda`, `tensordock`, `modal` (your own key or token) or `pool` (LogicPacks credits); default: the cheapest ready one | built |
| `--max-price USD` | most to pay per hour (default: your machine config) | built |
| `--hours H` | it stops at the latest after this long (default: your machine config) | built |
| `--idle MIN` | stop after this many idle minutes (default 30; 0 = off; else at least 5) | built |
| `--no-idle-stop` | no idle stop; it still stops at `--hours` | built |
| `--image NAME` | `pytorch` (default), `cuda`, `base`, or a docker image | built |
| `--disk GB` | disk size (default 30) | built |
| `--yes`, `-y` | rent without the confirm (scripts and agents) | built |
| `--open` | show the terminal in the hub instead of here | built |
| `-- COMMAND...` | run this command on the GPU (no terminal), print its output, then stop the GPU | built |
| `--keep` | with `-- COMMAND` or `--json`: leave the GPU running afterwards (stop it yourself with `lpc gpu stop ID`) | built |
| `--json` | one JSON object on stdout; renting with `--json` needs `--yes`, opens no terminal and writes the note | built |
| `--terminal` | a terminal on the GPU (the menu's default) | built |
| `--sync` | copy this folder to the GPU, open the terminal in it, sync both ways while it runs | built |
| `--note` | write `GPU-ACCESS.md` and `.lpc/gpu.json` here, open no terminal | built |
| `--move` | move the workspace to the GPU; the hub tab follows it | built |
| `--with-secrets PATH...` | also copy these files, which the secret rules keep back | built |
| `--bring-back`, `--no-bring-back` | on stop, copy the GPU's changes back (or not) without asking | built |
| `--no-input` | never ask; renting without `--yes` fails with `needs_confirm` instead (global lpc flag; also `LPC_NO_INPUT=1`) | built |
| `--stop-on-exit` | stop without asking when the terminal ends | planned (today: with no terminal to answer, stop is taken) |

Defaults for the price and hour limits come from your machine config, which you can change:

```sh
lp machine config max_price_usd_h 0.8
lp machine config max_hours 4
```

## Other commands

| command | what it does |
|---|---|
| `lpc gpu ls` | the GPUs this computer has running: id, provider, card, price per hour, cost so far, state, up time, when it stops |
| `lpc gpu ls --all` | also the ended ones and why they ended |
| `lpc gpu prices [GPU]` | current offers (card, price per hour, memory, provider, where); rents nothing |
| `lpc gpu ssh ID` | a terminal on a running GPU again; `--ask-stop` asks "Stop the GPU?" when it ends |
| `lpc gpu sync ID` | copy changes both ways now; `--push` only up, `--pull` only back |
| `lpc gpu stop ID` | stop one GPU; returns once the provider no longer lists it, and prints what it cost |
| `lpc gpu stop --all` | stop every GPU this computer rented, with the total cost |
| `lpc gpu stop ... --json` | the same, as `{"stopped": [...], "failed": N, "total_cost": USD}` |
| `lpc connect vast` | store your Vast.ai key (`lpc gpu connect vast` is the same command) |

## What goes on the GPU

A terminal is only one way to use a rented GPU. `lpc gpu` can also copy your folder to it and keep it in step, leave a
note for agents, or move the whole workspace onto it.

### The four modes

| mode | flag | what you get |
|---|---|---|
| terminal | `--terminal` | a terminal on the GPU, as before. Nothing is copied. |
| sync | `--sync` | this folder is copied to `~/<folder name>` on the GPU, the terminal opens in it, and changes go both ways while it runs |
| note | `--note` | `GPU-ACCESS.md` and `.lpc/gpu.json` in this folder: how to reach, sync and stop the GPU. No terminal. |
| move | `--move` | the workspace (files and agent chats) moves to the GPU and the hub keeps showing it in the same tab |

### The menu

At a terminal, once the GPU is up, `lpc gpu` asks:

```text
What do you want on the GPU? [t]erminal [s]ync [n]ote [m]ove
```

Press Enter for the terminal. A mode flag skips the menu.

With `--json`, or with no terminal and no mode flag, the mode is `note`. `lpc gpu` never prompts there.
`--move` still works with `--json`: see [Move](#move). A `-- COMMAND` run writes no note.

RunPod's proxy ssh cannot copy files. On such a machine the mode falls back to the terminal, and the answer carries a
`warning`: sync, note and move need RunPod's direct TCP ssh (expose port 22 on the pod).

### Flags

| flag | what it does |
|---|---|
| `--terminal` | a terminal only (the menu's default) |
| `--sync` | copy this folder up, open the terminal in it, sync both ways while it runs |
| `--note` | write `GPU-ACCESS.md` and `.lpc/gpu.json`, open no terminal |
| `--move` | move the workspace to the GPU and switch the hub tab to it |
| `--with-secrets PATH...` | also copy these files, which the secret rules would keep back (see below) |
| `--bring-back` | on stop, copy changes back without asking |
| `--no-bring-back` | on stop, leave the GPU's changes there and do not ask |

Use one mode flag at a time. Two mode flags are a usage error (exit 2).

### Sync

```sh
lpc gpu RTX4090 --sync
```

1. `lpc gpu` picks the files to copy (see [What is never copied](#what-is-never-copied)) and pushes them to
   `~/<folder name>` on the GPU.
2. The terminal opens in that folder.
3. While the terminal is open, changes on either side are copied to the other side. Changes sync in a few seconds each
   way (about 3-4 s on distant boxes).
4. When you leave the terminal, or stop the GPU, it asks `Bring changes back? [Y/n]`. Yes copies the GPU's changes into
   this folder. Then the GPU is stopped and you see the cost.

You can sync by hand at any time while the GPU runs:

```sh
lpc gpu sync ID            # one round, both ways
lpc gpu sync ID --push     # this folder to the GPU only
lpc gpu sync ID --pull     # the GPU to this folder only
```

Run it in the folder you rented from. `lpc gpu ls` shows the ids.

Without a terminal (`--json`, or an agent), the answer to "Bring changes back?" is yes, unless you pass
`--no-bring-back`.

### Conflicts

If a file changed on both sides, the newer one wins. The other copy is not lost: it is saved under
`.lpc/conflicts/<time>/<path>`, and a line goes to `.lpc/conflicts.log`. The count is in the JSON answer (`sync.conflicts`).

If a file was deleted on the GPU, the sync does not just delete it here: it moves it to `.lpc/trash/<time>/`, where it is
kept for 7 days.

### The note: GPU-ACCESS.md and .lpc/gpu.json

```sh
lpc gpu RTX4090 --note
```

`lpc gpu` writes two files in this folder. `GPU-ACCESS.md` is for people and agents to read. `.lpc/gpu.json` is the same
for programs. Both say how to reach the GPU, how to sync, how to stop it, and when it stops by itself. Neither is ever
copied to the GPU.

`.lpc/gpu.json` (an example):

```json
{"v": 1, "kind": "lpc-gpu", "id": "gpu-...", "state": "running", "mode": "note", "provider": "vast", "gpu": "RTX 4090",
 "price_per_hour": 0.4, "started": 1798700000, "deadline": 1798714400, "idle_stop_minutes": 30,
 "ended": null, "cost_usd": null, "started_utc": "2026-12-31T08:53:20Z", "deadline_utc": "2026-12-31T12:53:20Z",
 "ended_utc": null, "host": "gpu-host", "port": 41022, "user": "root",
 "ssh": "ssh -i ~/.logicpacks/ssh/... -p 41022 root@gpu-host", "ssh_key_path": "~/.logicpacks/ssh/...",
 "remote_dir": "~/my-project", "sync": null, "stop": "lpc gpu stop gpu-...",
 "sync_cmd": {"push": "lpc gpu sync gpu-... --push", "pull": "lpc gpu sync gpu-... --pull", "both": "lpc gpu sync gpu-..."},
 "terminal": "lpc gpu ssh gpu-...", "note": "GPU-ACCESS.md", "updated": 1798700000}
```

| field | meaning |
|---|---|
| `v`, `kind` | the schema: `1` and `lpc-gpu`. New fields may be added; none is renamed or removed while `v` is 1. |
| `id` | the rental id |
| `state` | `running`, then `stopped` |
| `mode` | `terminal`, `sync`, `note` or `move` |
| `provider`, `gpu`, `price_per_hour` | who rents it, the card, US dollars per hour |
| `started`, `deadline` | when it was ready, and when it stops at the latest (seconds since 1970) |
| `idle_stop_minutes` | the idle stop, `null` when off |
| `ended`, `cost_usd` | `null` while it runs; once stopped, when it ended and what it cost in US dollars |
| `started_utc`, `deadline_utc`, `ended_utc` | the same times as ISO 8601 text |
| `host`, `port`, `user` | the GPU's ssh address |
| `ssh` | the ssh command while it runs, `null` once stopped |
| `ssh_key_path` | where the ssh key is on this computer: the path only, never the key |
| `remote_dir` | the folder on the GPU (`~/<folder name>`) |
| `sync` | the sync state (`state`, `last_push`, `last_pull`, `conflicts`, `error`), else `null` |
| `stop` | `lpc gpu stop ID` |
| `sync_cmd` | `push`: `lpc gpu sync ID --push`, `pull`: `lpc gpu sync ID --pull`, `both`: `lpc gpu sync ID` |
| `terminal` | `lpc gpu ssh ID` |
| `note`, `updated` | the note's file name, and when the file was last written |
| `keeper` | with `--move` and no terminal: the process id of the background keeper (see [Move](#move)) |

A text that looks like a key or a token is never written: it is left out (`null`) instead. In a git folder, both files
are added to `.git/info/exclude` (on this computer only), never to `.gitignore`.

When the GPU stops, both files are rewritten as stopped, with the end time and the cost. They are kept, not deleted, so
an agent that reads them later sees that the GPU is gone.

### What is never copied

Secrets stay on this computer in every mode. `lpc gpu` never copies:

- `.env` and `.env.*` files (`.env.example`, `.env.sample` and `.env.template` are sent when nothing in them looks like a key)
- private keys and certificates: `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`
- the folders `.ssh/`, `.logicpacks/` and `.lpc/`, and vault files
- token files: `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`
- cloud logins: `.aws/`, `gcloud/`, `*credentials*.json`, `service-account*.json`
- any file whose start looks like a key or a token (the same check `lpc` uses everywhere before text leaves)

It also skips what `.gitignore` and `.lpcignore` leave out, plus `.git`, `node_modules`, `.venv` and `__pycache__`.
`lpc gpu` lists the files it kept back and why, never their content.

To copy one of those files anyway, name it:

```sh
lpc gpu RTX4090 --sync --with-secrets config/model.key
```

Only the paths you name are copied. Keys the GPU needs at run time, such as your own AI keys, go in as
environment variables on the ssh session. They are never stored on the GPU.

### Move

```sh
lpc gpu RTX4090 --move
```

1. `lpc gpu` installs the same version of `lpc` on the GPU. This can take several minutes on some hosts, so use
   `--hours 0.5` or more.
2. It copies the folder and the workspace state there: agent chats, checkpoints and terminals, with the same secret
   rules. Creative Studio state stays on this computer for now.
3. It starts `lpc .` on the GPU and forwards it over ssh. The hub ([lpc .](hub.md)) switches the same workspace tab to
   it. The tab shows a badge with the card, the price per hour and a stop button. Your chat goes on where it was.
4. On stop (the badge, `lpc gpu stop ID`, the idle stop or the deadline), the files and chats are copied back, the tab
   switches back to this computer, the GPU is stopped and you see the cost.

With `--json` (or no terminal), `lpc gpu` returns once the move is done. A small background keeper on this computer holds
the connection and keeps it alive. Every 5 minutes it copies the files and chats back as a checkpoint, and once more 2
minutes before the deadline or the idle stop. Its process id is `keeper` in `.lpc/gpu.json`, and its log is
`~/.logicpacks/gpu/keep-ID.log`. `lpc gpu stop ID` stops the keeper, brings the files and chats back, then stops the GPU. If the GPU then stops by itself with nobody there, at most about 5 minutes of work since the
last checkpoint can be lost.

While a workspace runs on a GPU, only you can use it. People you shared it with are asked to sign in and cannot get in
until it is back on this computer. Sharing a moved workspace is planned.

### Windows

When `rsync` is not there, `lpc gpu` copies with `tar` over ssh instead. Push and pull work the same. Live sync checks
for changes every few seconds.

Known limits on Windows:
- After `--move`, the workspace's local chat state is guarded by a marker file only (on macOS and Linux its folders are
  also made read-only; Windows has no read-only folders). Keep working on the GPU until `lpc gpu stop ID` brings it back.
- ssh connection sharing is off (the Windows ssh client has none), so each sync round opens its own connection.

### Sync errors

If copying fails, `lpc gpu` exits 1 with what went wrong. The GPU keeps running (it still bills), and the message says
how to stop it: `lpc gpu stop ID`.

## Own provider keys

You rent with your own account at the provider and pay the provider directly.

| provider | status | how to connect |
|---|---|---|
| Vast.ai | built | `lpc connect vast` |
| RunPod | built (no idle stop on the box: it stops at `--hours`) | `lpc connect runpod` |
| Lambda | built (no idle stop on the box: it stops at `--hours`) | `lpc connect lambda` |
| TensorDock | built (no idle stop on the box: it stops at `--hours`) | `lpc connect tensordock` |
| Modal | built | Modal's own token (`modal token new`) |
| More providers | planned | |
| LogicPacks credits (`pool`) | built: lights up by itself when you are signed in, have GPU credits and the LogicPacks API answers | `lpc login` |

```sh
lpc connect vast
```

It asks for the key without echo (or reads one line from stdin when there is no terminal), checks it once with Vast,
and stores it in this computer's vault. It is never printed and never written to a project file. Get a key from your
Vast.ai account page (the account needs credit). With no provider connected, `lpc gpu` tells you how to connect one and
rents nothing.

Your ssh key for rented GPUs is made once in `~/.logicpacks/ssh/` (`%USERPROFILE%\.logicpacks\ssh` on Windows). Only its public half
goes to the GPU. ssh here never uses your own ssh config or keys, and each rental keeps its own host key check.

## Stopping and leftover boxes

A GPU stops when any of these happens:

- You answer yes (or press Enter) at "Stop the GPU?".
- You run `lpc gpu stop ID` or `lpc gpu stop --all`.
- It has been idle for its idle time (default 30 minutes), unless you turned that off.
- It reaches its deadline (`--hours`, or your machine config).
- The terminal window is closed while you are on the GPU: nobody can answer, so it is stopped.
- Starting fails or you press Ctrl-C while it starts: it is stopped right away.
- A `-- COMMAND` run finishes, whatever its exit code, unless you passed `--keep`.

Two cases keep running on purpose, so stop them yourself: `--keep`, and `--yes --json` with no `-- COMMAND` (an agent
gets the `ssh` command and the `stop` command in the answer). Both still stop at their idle time and deadline.

Every rental is written down on this computer before the provider is asked, so `lpc gpu ls` finds it even after a crash.
`lpc gpu ls` also notices boxes that stopped on their own (idle or deadline) and marks them ended.

To find and stop leftovers:

```sh
lpc gpu ls
lpc gpu stop --all
```

If a stop fails, `lpc gpu` says so plainly: the box may still bill, and you should run `lpc gpu stop ID` again. You can
always check and stop it in your provider's own dashboard too.

## Safety: stop to stop paying

- A rented GPU bills by the minute until it is stopped. Closing your laptop does not stop it; stopping it does.
- `lpc gpu` never ends without telling you what still runs, what it costs per hour and how to stop it.
- The price you see is the provider's price per hour. The confirm shows the most it can cost before its deadline.
- Renting needs a confirm at a terminal or `--yes`. With no terminal and no `--yes`, it rents nothing and exits 5 (`needs_confirm`).
- An AI agent (a process with `LP_AGENT` set) cannot rent unless you opted in once at a terminal:
  `lp machine config allow_rent true`. Without it, renting stops with `forbidden` (exit 13) and nothing is rented.
- Secrets never leave this computer unless you name them with `--with-secrets`. See
  [What is never copied](#what-is-never-copied).
- No paid action happens behind your back: `lpc gpu ls` and `lpc gpu prices` never rent anything.

## JSON output

`lpc gpu ls --json`:

```json
{"rentals": [{"id": "...", "provider": "vast", "provider_id": "...", "gpu": "RTX 4090", "dph": 0.4, "cost_usd": 0.12,
  "state": "running", "started": 1798700000, "deadline": 1798714400, "idle_stop_minutes": 30, "end_reason": null}],
 "notes": []}
```

`dph` is the price per hour in US dollars; `cost_usd` is the cost so far.

`lpc gpu prices --json`: `{"offers": [{"gpu", "dph", "vram_gb", "provider", "where", ...}], "errors": [...]}`.

`lpc gpu RTX4090 --yes --json` (rents, leaves it running, opens no terminal) and
`lpc gpu RTX4090 --yes --json -- nvidia-smi` (rents, runs the command, stops):

| field | meaning |
|---|---|
| `id` | the rental id (`gpu-...`), for `lpc gpu ssh ID` and `lpc gpu stop ID` |
| `provider` | `vast` or `pool` |
| `provider_id` | the provider's own id |
| `gpu` | the card |
| `price_per_hour` | US dollars per hour |
| `state` | `running`, or `destroyed` once stopped |
| `ssh` | the ssh command, while it runs |
| `stop` | the command that stops it |
| `cost_so_far` | US dollars so far (final once stopped) |
| `deadline` | when it stops at the latest (seconds since 1970) |
| `idle_stop_minutes` | the idle stop, `null` when off |
| `remote_exit_code` | with `-- COMMAND`: the command's exit code on the GPU |
| `output` | with `-- COMMAND`: its output (the last 20000 characters) |
| `mode` | `terminal`, `sync`, `note` or `move` (with `--json` and no mode flag: `note`) |
| `note_path` | where `GPU-ACCESS.md` was written, when there is a note |
| `sync` | with `--sync` or `--move`: `state` (`running`, `stopped` or `error`), `last_push`, `last_pull` (seconds since 1970), `conflicts` (a count), `error` |
| `move` | with `--move`: `state`, the local `url` the hub shows, `remote_dir` (the folder on the GPU) and `files` (how many were copied) |
| `warning` | when the mode fell back to the terminal, why (for example RunPod's proxy ssh) |

`lpc gpu sync ID --json` answers `{"id": "...", "sync": {...}}` with the same `sync` object.

Every `--json` answer also carries `"ok"`, `"command": "gpu"` and `"exit_code"`. If you answer no at the confirm, the
answer is `{"rented": false}`. On failure stdout holds one error object, for example with no provider connected:

```json
{"ok": false, "error": {"code": "missing_dependency", "message": "No GPU provider is set up yet. Connect your own Vast.ai account ...", "hint": "lpc connect vast"}, "exit_code": 9, "command": "gpu"}
```

## Exit codes

lpc commands share one table. The ones `lpc gpu` returns:

| code | name | when |
|---|---|---|
| 0 | `ok` | rented and stopped, still running by your choice, you declined the confirm, or `ls` / `prices` / `stop` worked |
| 1 | `error` | renting, starting or stopping failed (a failed stop says the box may still bill), the `-- COMMAND` exited non-zero on the GPU (see `remote_exit_code`), or copying files failed (the GPU keeps running: stop it with `lpc gpu stop ID`) |
| 2 | `usage` | an unknown option, a bad `--idle`, nothing after `--`, `stop` or `sync` with no id, `sync --push --pull`, two mode flags, `ssh` with `--json`, or a machine id that has ended |
| 3 | `not_signed_in` | `--provider pool` (LogicPacks credits) without a sign-in: `lpc login`, or your own key (`lpc connect vast`) |
| 4 | `api_unavailable` | LogicPacks credits are the way to rent and LogicPacks GPU is not reachable right now (signed in or not); your own Vast key still works |
| 5 | `needs_confirm` | renting needs a confirm and there is no terminal (or `--no-input` / `--json`): pass `--yes` |
| 6 | `not_found` | no rental with that id (`lpc gpu ls` shows the ids) |
| 7 | `limit` | no offer under your price limit (the message shows the cheapest and the `--max-price` to allow it), or no offer at all right now |
| 8 | `conflict` | LogicPacks GPU says you already have a rental running on credits: `lpc gpu ls`, then `lpc gpu stop ID` |
| 9 | `missing_dependency` | no GPU provider ready: no Vast key (`lpc connect vast`) and no LogicPacks credits, a provider whose own key or tool is missing, or no ssh on this computer |
| 10 | `unsupported` | `lpc gpu` is not in this build yet |
| 12 | `network` | the provider could not be reached |
| 13 | `forbidden` | an AI agent tried to rent without `allow_rent`, or GPUs are not part of what was shared with you in someone's workspace |
| 130 | `interrupted` | stopped with Ctrl-C while it was starting (the GPU is stopped too) |

Scripts should read `error.code` (with `--json`) rather than the message text, which can change.

## Offline

- `lpc gpu` with your own Vast.ai key does not need the LogicPacks API at all.
- LogicPacks credits (`--provider pool`) need a sign-in ([lpc login](login.md)) and the LogicPacks API. When it does not
  answer, `lpc gpu` says so and uses your own provider; with `--provider pool`, or with no own provider, it rents nothing
  (exit 9).
- When the provider cannot be reached, nothing is rented. If it drops while a GPU runs, `lpc gpu ls` and `lpc gpu stop`
  work again once it answers.

## Examples

### Mac and Linux

```sh
lpc connect vast
lpc gpu prices RTX4090
lpc gpu RTX4090
lpc gpu RTX4090 --max-price 0.6 --hours 2 --idle 15
lpc gpu A100 --open
lpc gpu RTX4090 --yes -- python train.py
lpc gpu RTX4090 --sync
lpc gpu sync gpu-... --pull
lpc gpu ls
lpc gpu stop --all
```

### Windows (PowerShell)

Uses the OpenSSH client built into Windows.

```powershell
lpc connect vast
lpc gpu RTX4090
lpc gpu ls --json | ConvertFrom-Json
lpc gpu stop --all
```

### For agents

```sh
lpc gpu prices RTX4090 --json                         # rents nothing
lpc gpu any --yes --json -- nvidia-smi                # rents, runs it, stops; needs allow_rent for agents
lpc gpu RTX4090 --yes --json                          # rents and leaves it running: the answer has ssh and stop
cat .lpc/gpu.json                                     # the same, written in this folder (GPU-ACCESS.md for reading)
lpc gpu RTX4090 --yes --json --sync                   # also copies this folder up (secrets stay here)
lpc gpu sync ID --pull --json                         # bring the results back
lpc gpu ls --json
lpc gpu stop --all --json                             # always stop what you rented
```

## Related

- [lpc gen](gen.md): images and videos from the terminal
- [lpc login](login.md): sign in for LogicPacks credits
- [lpc (hub)](hub.md): the LogicPacks page, with the Terminal tile
