# GPUs

Live hourly prices, and three ways to get a GPU. Human page: https://logicpacks.io/gpu

```sh
logicpacks gpu prices            # lowest and median $/h by model, verified hosts with reliability >= 0.98 (Vast.ai, as-is)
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

## 2. A GPU grant (we sponsor it)

```sh
logicpacks gpu login --email you@example.com          # worldwide; email stored only, never used to message you
logicpacks gpu grant apply --idea "what you will build" --github https://github.com/<you> [--sdg 4] [--gpu "RTX 3090"]
logicpacks gpu grant status [<id>]                     # also https://logicpacks.io/gpu/status?id=<id>
logicpacks gpu credits                                 # 1 GPU credit = $0.01 of provider cost
logicpacks gpu price --gpu 3090 --minutes 60           # what it would cost at most; starts nothing
logicpacks gpu launch --grant <id> --gpu 3090 --hours 1 [--image pytorch|cuda|comfyui|ollama] [--ssh-key ~/.ssh/id_ed25519.pub]
logicpacks gpu status <gl_id>                          # ssh command once running
logicpacks gpu stop <gl_id>
```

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
- It runs on the LogicPacks sponsor Vast account. Our provider key stays on our server (an infrastructure secret, never a user
  key); it is never sent to you or to the box. The box only has Vast's own per-instance key, which can stop that one box.
- Credits are used per started minute from the moment the box is running. At zero credits or the time limit our server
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
- Without `--image` our server picks its standard setup (PyTorch today; this can change). Pass `--image pytorch` to always get that image.
- Images come from an allowlist; GPUs from an allowlist (RTX 3060, 3090, 4090, A6000, L40S) on offers up to $0.80/h.
- Known crypto miners are killed and the box is ended. Usage (account, GPU, price, start, end, credits) is logged.
- Total grant spend per day has a hard ceiling; when reached, launches wait until 00:00 UTC.

## 3. No GPU

Most web apps and APIs need no GPU: LogicPacks Deploy runs backends on CPUs ([deploy](https://logicpacks.io/deploy/terms)).

Terms: https://logicpacks.io/gpu/terms
