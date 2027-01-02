# Your own provider keys

lpc works without a LogicPacks account. Bring your own keys (OpenAI, Anthropic, OpenRouter, Gemini, Replicate, fal,
Vast, ...) or a local model (Ollama, LM Studio), and every call goes straight from your computer to that provider,
billed to your provider account, 0 LogicPacks credits. When you are signed in (`lpc login`) and the LogicPacks API
answers, credits are there too. Each feature picks one, see [Who pays](#who-pays).

Keys are never printed, never logged, and never taken from a command line. lpc reads a value from a hidden prompt,
stdin, or the environment.

## Which key serves what

lpc looks for each key under one name: first in the environment, then in this computer's LogicPacks vault
(`~/.logicpacks`, encrypted; the same vault `lp` uses).

| Feature | Commands | Key names (any one is enough) |
|---|---|---|
| Chat and the coding agent | `lpc code .`, the hub's agent box | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`, `MISTRAL_API_KEY`, `GROQ_API_KEY`, `XAI_API_KEY`; or a local Ollama (port 11434) / LM Studio (port 1234) |
| Images and video | `lpc gen image\|video`, `lpc creative .` | `OPENAI_API_KEY`, `GEMINI_API_KEY` (or `GOOGLE_API_KEY`), `REPLICATE_API_TOKEN`, `FAL_KEY` |
| GPU rental | `lpc gpu RTX4090` | `VAST_API_KEY` |
| Deploy, share with your own domain | `lpc deploy`, `lpc share --domain` | your Cloudflare: `lpc connect cloudflare` (wrangler sign-in or a token), or `CLOUDFLARE_API_TOKEN` |
| Push to GitHub | `lpc push` | your GitHub: `lpc connect github` (your `gh` login or a code you approve), or `LPC_GITHUB_TOKEN` |
| Email | `lpc mail .` | your mail account's app password or OAuth, kept as `mail:<address>` ([mail.md](mail.md)) |

A custom OpenAI-compatible endpoint (LiteLLM, vLLM, Together, Ollama over a tunnel) is kept as
`LP_OWN_<NAME>_KEY` with its base URL.

## Add a key

### For one shell or CI: the environment

```sh
export OPENAI_API_KEY=...        # set it from your secret store; do not paste keys into shared scripts
lpc gen image "a red fox"
```

### To keep it on this computer: `lpc keys own`

```sh
lpc keys own providers                          # what you can bring a key for, and the vault name each one uses
lpc keys own add openai                         # asks for the key (hidden) on a terminal
printf %s "$KEY" | lpc keys own add replicate --stdin --json    # agents and scripts: the key from stdin
lpc keys own add anthropic --from-env ANTHROPIC_API_KEY        # or from a variable you name
lpc keys own add vast --no-check                # skip the provider's free key check
lpc keys own ls                                 # the keys here (masked), which lpc features each one serves
lpc keys own rm fal --yes                       # forget one on this computer
```

Providers: `openai`, `anthropic`, `google` (alias `gemini`, kept as `GEMINI_API_KEY`), `deepseek`, `mistral`, `groq`,
`openrouter`, `xai`, `replicate`, `vast`, `fal`. `lpc keys ls|add|rm|providers` is short for `lpc keys own ...`.

- The key stays on this computer: `lpc keys own` makes no LogicPacks API call. `add` checks the key with one free call
  to the provider (`GET /models`) where the provider has one; a key the provider refuses (401/403) is not kept and
  the command exits 13 (`forbidden`). When the provider cannot be reached, the key is kept and `check` says
  `unreachable`.
- The value is never taken from the command line, never printed and never in `--json`. Without a terminal and
  without `--stdin` / `--from-env`, `add` exits 5 (`needs_confirm`) instead of waiting for input.
- Replacing a stored key and removing one ask first. `--yes` (or `LPC_YES=1`) answers yes; with `--json` or
  `--no-input` and no `--yes`, the command exits 5 (`needs_confirm`) and changes nothing.
- `rm` of a provider with no own key here exits 6 (`not_found`). An unknown provider or a wrong mix of flags exits
  2 (`usage`).

`--json` output (one object on stdout; every object also has `ok`, `command` and `exit_code`):

| Command | Fields |
|---|---|
| `lpc keys own ls` | `keys`: a list of `{provider, vault_name, hint, added, serves, checked}` (`hint` is masked, `added` a Unix time, `serves` the lpc features it is used for); `env`: the vault names of keys set in the environment |
| `lpc keys own add` | `added` (provider), `vault_name`, `hint`, `replaced`, `check` (`ok`, `unreachable` or `skipped`), `serves`, `where` |
| `lpc keys own rm` | `removed` (provider), `vault_name`, `had` |
| `lpc keys own providers` | `providers`: a list of `{name, label, kind, vault_name}` (`kind` is `coding`, `media` or `gpu`) |

Example:

```sh
$ printf %s "$FAL_KEY" | lpc keys own add fal --stdin --no-check --json
{"ok":true,"added":"fal","vault_name":"FAL_KEY","hint":"abc…xyz","replaced":false,"check":"skipped","serves":["gen","image","studio","video"],"where":"this computer","command":"keys","exit_code":0}
```

### Other keys: `lpc connect`, and the `logicpacks` command

```sh
lpc connect vast                                # Vast key: checked once against Vast, then kept in the vault
lpc connect cloudflare                          # Cloudflare (wrangler sign-in, or --token-stdin)
lpc connect github                              # GitHub
```

Two things `lpc keys own` does not do are in the `logicpacks` command that comes in the same package (the older
docs call it `lp`; on macOS plain `lp` is the printer command). It writes the same vault names, so lpc uses these
keys too:

```sh
logicpacks keys own add custom --name mylitellm --base-url https://llm.example.com/v1 --local   # an OpenAI-compatible endpoint
logicpacks keys own add openai                  # without --local: also sent to your LogicPacks account once
                                                # (sealed for the gateway), so your hosted workspaces can use it
logicpacks key add FAL_KEY --hosts queue.fal.run,fal.run                # any key, limited to the hosts you name
```

See what is there, never the values:

```sh
lpc keys own ls                 # your own provider keys here (masked), and which are set in the environment
logicpacks key ls               # everything in the vault: names, masked hints, allowed hosts
lpc doctor                      # which provider keys lpc can see (present / absent)
lpc whoami --json               # your account if signed in, and own_keys (see below)
```

`own_keys` in `lpc whoami --json` lists the names stored in this computer's vault, except your LogicPacks key. It
does not list keys that are only set in the environment (`lpc keys own ls` shows those under `env`), and it can
include vault entries that are not provider keys, such as `mail:<address>` from `lpc mail add`.

Remove: `lpc keys own rm openai --yes`, `logicpacks key kill FAL_KEY`, `lpc connect rm github`.

## Who pays

For each call lpc picks a route:

- **own**: you have a key for this feature (table above). Used first.
- **credits**: no own key, you are signed in, the LogicPacks API answers, and you have credits of that kind.
- **none**: neither. The command says what to add and exits 3 (`not_signed_in`) or 9 (`missing_dependency`).

`LPC_PREFER=credits` tries credits first (your own key is still the fallback); any other value means the default
order. `lpc gen --own` / `--credits` force one for a single call.
When the LogicPacks API is down, own keys and local models keep working; lpc says plainly that credits are off.

On credits, lpc passes the LogicPacks key to its own child servers (lpws, Creative Studio) in their environment
only; it is never written in a project folder, printed, or put in argv. Keys from your LogicPacks account reach
lpc as placeholders (`lp_sealed_...`), which the local key service swaps for the real value only on HTTPS calls to
the hosts that key allows.

## More

- Env variables lpc reads: [env.md](env.md). Exit codes: [exit-codes.md](exit-codes.md).
- The vault, placeholders and `logicpacks run --keys`: `docs/keys.md` in the repository.
