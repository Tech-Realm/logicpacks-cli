# lpc gpu

Rent a GPU with your own provider account, get a terminal on it, and stop it when you are done.

## Synopsis

```sh
lpc gpu [GPU] [--provider NAME] [--max-price USD] [--hours H] [--idle MIN | --no-idle-stop]
              [--image pytorch|cuda|base|IMAGE] [--disk GB] [--yes] [--open] [--keep] [--json] [-- COMMAND...]
lpc gpu ls [--all] [--json]
lpc gpu prices [GPU] [--provider NAME] [--json]
lpc gpu ssh ID [--ask-stop]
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
4. Terminal. When ssh answers, an interactive terminal opens on the GPU. Ctrl-C goes to the remote shell, not to `lpc`.
   Leave with Ctrl-D or `exit`.
5. On exit it asks `Stop the GPU? (cost so far $...) [Y/n]`. Stop is the default: press Enter and it is stopped, and you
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
| `--json` | one JSON object on stdout; renting with `--json` needs `--yes` and opens no terminal | built |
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
| `lpc gpu stop ID` | stop one GPU; returns once the provider no longer lists it, and prints what it cost |
| `lpc gpu stop --all` | stop every GPU this computer rented, with the total cost |
| `lpc gpu stop ... --json` | the same, as `{"stopped": [...], "failed": N, "total_cost": USD}` |
| `lpc connect vast` | store your Vast.ai key (`lpc gpu connect vast` is the same command) |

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
| 1 | `error` | renting, starting or stopping failed (a failed stop says the box may still bill), or the `-- COMMAND` exited non-zero on the GPU (see `remote_exit_code`) |
| 2 | `usage` | an unknown option, a bad `--idle`, nothing after `--`, `stop` with no id, `ssh` with `--json`, or a machine id that has ended |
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
lpc gpu ls --json
lpc gpu stop --all --json                             # always stop what you rented
```

## Related

- [lpc gen](gen.md): images and videos from the terminal
- [lpc login](login.md): sign in for LogicPacks credits
- [lpc (hub)](hub.md): the LogicPacks page, with the Terminal tile
