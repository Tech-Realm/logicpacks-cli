# GPUs

Live hourly prices, and three ways to get a GPU. Human page: https://logicpacks.io/gpu

```sh
logicpacks gpu prices            # lowest and median $/h by model, verified hosts with reliability >= 0.98
```

## 1. Your own provider account (you pay the provider)

```sh
logicpacks key add VAST_API_KEY --provider vast --hosts console.vast.ai   # your key, local vault only
logicpacks machine config allow_rent true                                  # one-time opt-in, at a terminal
logicpacks gpu launch --gpu 4090 --hours 1 --max-spend 1 [--image pytorch|cuda|comfyui]
logicpacks machine ssh <id>        logicpacks gpu stop <id>
```

The key never leaves your machine: `lp` talks to Vast through LogicPacks keys, which swaps the real value in on the way out.
Every box carries `lp-guard`, which destroys it at the hour limit or when idle, and the local reaper destroys anything past its
deadline. Daily cap: `logicpacks machine config daily_cap_usd <usd>`. Details: [machines.md](machines.md).

## 2. A GPU grant

```sh
logicpacks gpu login --email you@example.com          # worldwide; email stored only, never used to message you
logicpacks gpu grant apply --idea "what you will build" --github https://github.com/<you> [--sdg 4] [--gpu "RTX 3090"]
logicpacks gpu grant status [<id>]                     # also https://logicpacks.io/gpu/status?id=<id>
logicpacks gpu credits                                 # GPU credits are GPU time: a bigger card uses them faster
logicpacks gpu price --gpu 3090 --minutes 60           # what it would cost at most; starts nothing
logicpacks gpu doctor                                  # checks DNS, the API, your sign-in, ssh and your key; starts nothing
logicpacks gpu launch --grant <id> --gpu 3090 --hours 1 [--image pytorch|cuda|comfyui|ollama] [--key ~/.ssh/id_ed25519]
logicpacks gpu status <gl_id>                          # how to get in, once running
logicpacks gpu exec <gl_id> -- nvidia-smi              # one command there; also gpu put / gpu get for files
logicpacks gpu doctor <gl_id>                          # the connection and the login to a running GPU
logicpacks gpu stop <gl_id>
```

**SSH key.** A GPU accepts one key: the one it was started with. `gpu launch` prints it (`key: <file> (SHA256:...)`) and takes
`--key FILE` (the private key or its `.pub`), else `LP_GPU_KEY`, else `~/.ssh/id_ed25519` (then `id_ecdsa`, `id_rsa`), else lp's own key
in `~/.logicpacks/gpu`, made once. `gpu exec`, `put`, `get` and the `ssh -i <file> -p <port> root@<host>` line it shows use that same
key. The address is the GPU host's own, on a high port: the network you connect from must allow outbound TCP to it. If it does not
(some sandboxes allow only HTTPS), start and use the GPU from a LogicPacks workspace instead.

**Files that are only on the machine are deleted when it ends**: when you stop it, at its time, credit or traffic limit, or when the
provider's machine fails. Copy your results first. `gpu status` shows the command with the port and address; put your own path in:

```sh
scp -r -P <port> root@<host>:/root/YOUR_FILES .        # while the job runs, and once more at the end
```

These commands don't save results for you. If your account has a file store, results that a job on the machine saved there (with
`lp-save`) stay after it ends.

We aim to review within 24 hours. A web application (no account) is claimed with `logicpacks gpu grant claim <id>`.
The default grant is 60 credits, about 1 hour of a mid-range GPU at today's prices.

How a grant box works:
- It runs through our server on the machine of an independent GPU cloud host, which can fail to start or drop mid-run. Our provider key stays on our server (an infrastructure secret, never a user
  key); it is never sent to you or to the box. The box only has a key that can stop that one box.
- Credits are used per started minute from the moment the box is running, rounded up to a whole credit at the end (at least
  1 credit a run). At zero credits or the time limit our server
  destroys the box; a guard on the box also ends it shortly after the limit. A box that fails to start costs nothing.
- Downloads and uploads are limited to 100 GB per launch, both directions together, or 25 GB on some machines. `gpu launch` shows
  the limit of the machine and what happens at it, and asks before it starts. Without a terminal it starts nothing unless you pass
  `--yes`, which accepts the price and the limit; with `--json` also `--max-credits N`, the most you agreed to. `gpu price` shows both and never
  starts anything. `gpu status` warns at
  50% and 80%. At the limit billing stops. Where LogicPacks saves your results, the job stops, the results are saved and the box
  ends. Elsewhere you have 30 minutes to copy your files off; then the box ends and its files are deleted.
- `gpu launch --wait N` waits up to N x 10 seconds until the machine is ready. For scripts, the exit code says how it went:

  | Exit code | Meaning |
  |---|---|
  | 0 | the machine is ready (or was ready and has already finished) |
  | 1 | it ended before it was ready; the reason is on stderr |
  | 3 | it is still starting. It may still come up and is billed from then on: check `gpu status <gl_id>` or end it with `gpu stop <gl_id>` |

  With `--json` the same text is in `error`. If the launch itself is refused, nothing starts and the code is 1 or 2. Without `--wait`
  the command returns 0 as soon as the launch is accepted.
- Some GPUs open before all tools are there. Then the status says "The first 30 seconds are free", and if you stop within them it costs
  nothing, up to 3 times a day.
- Without `--image` our server picks its standard setup (PyTorch today; this can change). Pass `--image pytorch` to always get that image.
- Images come from an allowlist; GPUs from an allowlist (RTX 3060, 3090, 4090, A6000, L40S).
- Known crypto miners are killed and the box is ended. Usage (account, GPU, price, start, end, credits) is logged.
- When no more grant GPUs can start today, `gpu launch` says so; they start again at 00:00 UTC.

## 3. From Python and notebooks

```python
from logicpacks import gpu                  # pip install logicpacks; sign in once with: logicpacks login

gpu.prices()                                # rents nothing
g = gpu.start("RTX 3060", minutes=30)       # shows the price and the limits, asks, waits until it is ready
g.put("data")                               # into ~/work on the machine
g.run("pip install -r data/requirements.txt")
g.python("train.py")                        # a file from here, or a string of code
g.get("out")                                # back into this folder
g.stop()                                    # ends the cost; everything on the machine is deleted
```

- `start()` never starts a GPU without a yes. "Run all" in a notebook can't give it. In a script, pass `confirm=True` and `max_credits=N`,
  the most the person agreed to. A GPU that is already running is used again; no second one is started.
- In a notebook, the import also adds `%%gpu`: that cell runs on the GPU and variables stay from cell to cell. It never starts a GPU.
  `%%gpu --restart` clears the variables.
- If the connection drops, the work goes on there and the output continues where it stopped. If you close the notebook, the GPU runs on and
  costs credits until its end time: `gpu.current()` finds it again, also from a new notebook.
- Only text, PNG and JPEG pictures and files come back. Nothing from the machine is run on your computer.
- Errors are `gpu.GpuError` with a `code` for programs, for example `no_credits`, `none_free`, `not_confirmed` or `price_changed`.

The same from a terminal, on a GPU that is already running:

```sh
logicpacks gpu exec <gl_id> -- nvidia-smi   # output live, its exit code is returned
logicpacks gpu put <gl_id> data             # into ~/work there
logicpacks gpu get <gl_id> out              # from ~/work there
```

A whole job on a new GPU in one command (macOS and Linux; on Windows use `logicpacks gpu launch` and the ssh command it shows, or run this in WSL or a LogicPacks workspace): `logicpacks gpu run --gpu 4090 --minutes 30 --up job.sh -- bash job.sh`
shows the price and the command that starts it. What the job writes to `./out` comes back to your computer, then the GPU is stopped.
Name the files it must make with `--expect film.mp4` (repeatable): if one is missing, the job counts as failed. `--out` must be a new or empty folder.
It runs in the background: `logicpacks gpu job <id> --wait 540` waits for the next step, also while the owner of a workspace is still being asked. A coding agent runs it again until the job is done, so the person gets the result without asking.

### Short guide for coding agents

1. Check the price: `logicpacks gpu price --gpu "RTX 3060" --minutes 30` (MCP: `gpu_price`). It never starts anything.
2. Tell the person the most it can cost and wait for a yes. Never choose the number or add `--yes` yourself.
3. Start it with that number: `logicpacks gpu launch --credits --gpu "RTX 3060" --hours 0.5 --max-credits <number> --yes --wait 30` (`gpu_launch`).
   In a workspace its owner may also be asked in the browser: show the person the link.
4. Copy files there, run, look at the output: `gpu put`, `gpu exec` (`gpu_put`, `gpu_run`).
5. Copy the results back and look at them: `gpu get` (`gpu_get`). Files that are only on the machine are deleted when it ends.
6. Stop it: `logicpacks gpu stop <gl_id>` (`gpu_stop`). It costs credits until then.

## 4. No GPU

Most web apps and APIs need no GPU: LogicPacks Deploy runs backends on CPUs ([deploy](https://logicpacks.io/deploy/terms)).

Terms: https://logicpacks.io/gpu/terms
