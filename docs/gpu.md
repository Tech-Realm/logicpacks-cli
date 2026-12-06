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
logicpacks gpu launch --grant <id> --gpu 3090 --hours 1 [--image pytorch|cuda|comfyui|ollama] [--ssh-key ~/.ssh/id_ed25519.pub]
logicpacks gpu status <gl_id>                          # ssh command once running
logicpacks gpu stop <gl_id>
```

We aim to review within 24 hours. A web application (no account) is claimed with `logicpacks gpu grant claim <id>`.
The default grant is 60 credits, about 1 hour of a mid-range GPU at today's prices.

How a grant box works:
- It runs on the LogicPacks sponsor Vast account. Our provider key stays on our server (an infrastructure secret, never a user
  key); it is never sent to you or to the box. The box only has Vast's own per-instance key, which can stop that one box.
- Credits are used per started minute from the moment the box is running. At zero credits or the time limit our server
  destroys the box; a guard on the box also ends it shortly after the limit. A box that fails to start costs nothing.
- Images come from an allowlist; GPUs from an allowlist (RTX 3060, 3090, 4090, A6000, L40S) on offers up to $0.80/h.
- Known crypto miners are killed and the box is ended. Usage (account, GPU, price, start, end, credits) is logged.
- Total grant spend per day has a hard ceiling; when reached, launches wait until 00:00 UTC.

## 3. No GPU

Most web apps and APIs need no GPU: LogicPacks Deploy runs backends on CPUs ([deploy](https://logicpacks.io/deploy/terms)).

Terms: https://logicpacks.io/gpu/terms
