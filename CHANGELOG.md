# Changelog

All notable changes to the LogicPacks CLI (`lp` / `logicpacks`) and LogicPacks keys. Versions are the PyPI versions of
[`logicpacks`](https://pypi.org/project/logicpacks/); each has a matching GitHub release with checksums from 1.0.21 on.

**Release policy:** Releases are batched, each with notes here.

## 1.1.2 (2027-01-02)

- `lpc gpu` does more once the GPU is up: `--terminal` opens a terminal on it, `--sync` keeps this folder in live sync both ways, `--note` writes an access note (`GPU-ACCESS.md`) for your agents, and `--move` moves the workspace onto the GPU, with the hub tab following it. Secrets (keys, tokens, `.env` files) stay on your computer in every mode unless you name a file with `--with-secrets`.
- `lpc gen` now exits 4 (`api_unavailable`) when you are signed in and the LogicPacks API is unreachable; it was 3. The message says credits are off for now and names `lpc keys add <provider>` for your own key. Scripts that check the exit code may need an update.
- An upgraded `lpc` fetches the native parts it pins (binaries 0.1.1) on its next command; offline, the ones already installed keep working, with a one-line note.
- Correction to the 1.1.0 notes: `pipx install logicpacks` gives you `lpc` and `logicpacks` (the `lp` CLI); there is no bare `lp` command, since CUPS already has one. `python -m lp` also works.

## 1.1.1.1 (2027-01-02)

- Security: `lpc mail` no longer attaches or saves secret files (ssh keys, credentials, .env); an agent can't be tricked into sending them. A refused file stops the command with exit 13 before anything is sent or drafted. `lpc mail save` no longer writes an attachment into key folders, shell startup files or other places where a file runs by itself. To mail one such file on purpose, a person at a terminal can name it with `--with-secrets FILE` and type yes.
- The Mail page's built-in agent can no longer attach those files to a draft either. This uses the new lpmail, which lpc downloads by itself.
- Updated native parts (binaries 0.1.1): the local page now refuses cross-site requests.

## 1.1.1 (2027-01-02)

- `lpc gpu` rents on RunPod, Lambda, TensorDock and Modal too, with your own key or token (`--provider`, or the cheapest ready one), next to Vast.ai and LogicPacks credits. `lpc connect runpod|lambda|tensordock` stores the key in the local key store, never printed. RunPod, Lambda and TensorDock have no idle stop on the box: they stop at `--hours`, and `lpc gpu ls` stops a rental that is past its deadline and finds boxes this computer lost track of.
- `lpc credits` shows your LogicPacks AI, Studio and GPU credits (the credits part of `lpc whoami`); `--cached` answers from the last known numbers without the network. Signed out is exit 3; when the LogicPacks API does not answer it is exit 4 and shows the last known numbers.
- `lpc keys own add|ls|rm|providers` keeps your own provider keys (OpenAI, Anthropic, Google, OpenRouter, Replicate, Vast, fal and more) in this computer's vault, for `lpc gen`, `lpc gpu` and the agent, with no sign-in. Values are never printed.
- Own-key pictures and video from more providers: Black Forest Labs (FLUX), Ideogram, Stability AI, Recraft, Luma, Runway, Kling and MiniMax Hailuo, plus ComfyUI and Automatic1111/Forge on your own machine with no key. One command and one result for all of them: `python -m lp.mediaprov list|providers|gen`.
- `lpc spaces claim` registers this computer's spaces signing key for your @handle (for sync and shared spaces), and `lpc spaces import-check DIR` shows what importing a notes folder into a space would do, without changing anything.
- `lp deploy --cloudflare` also deploys a Worker (a folder with `wrangler.toml` or `worker.js`) to your own Cloudflare Workers.
- `lpc doctor --fetch` downloads the native parts this `lpc` pins (SHA-256 checked); the installers run `lpc update --version` with the release they install.
- Installers and packages notice the CUPS printer command that is also called `lpc` (macOS, Linux with `cups-bsd`) and print a one-line fix; `logicpacks lpc ...` and `python -m lp.lpc ...` always reach LogicPacks.
- Man page and shell completions (bash, zsh, fish, PowerShell) for every `lpc` command. Package recipes for Debian/Ubuntu (apt), Fedora/RHEL (rpm), Arch (AUR), snap, Chocolatey, Scoop, a standalone Windows zip for winget and a Nix flake are in `install/distros`, with "Open with LogicPacks" for Finder, Explorer and Linux file managers.
- Docs for every `lpc` command in `docs/lpc`: quick starts for macOS, Linux and Windows, troubleshooting, exit codes, environment variables, an SDK cookbook with runnable recipes, a guide for coding agents and a full `llms-full.md` reference.
- The same exit code for the same problem everywhere: signed out is 3 (`not_signed_in`, also `lpc gen --credits` and GPU credits), the LogicPacks API not answering is 4 (`api_unavailable`, also `lpc gpu` and `lpc spaces claim`), said in plain words without a raw server answer; GPU price calls give up after 6 seconds. Messages name `lpc login`, `lpc connect cloudflare` and `lpc keys add <provider>`, not the `lp` commands.
- `lpc share` says in one sentence when the LogicPacks link service gives no answer.
- `lpc spaces open` never opens a browser when `LP_NO_BROWSER` or `LPC_NO_BROWSER` is set, says why there is no URL with `--no-open --json`, and waits up to 20 seconds for a starting page server on a busy computer.
- Spaces on this computer: a space name with `..` can no longer write outside the spaces folder, a line break in a note's title, category or tags can no longer change its author line, and an out-of-range `limit` is refused instead of failing.
- Modal GPU calls fail in seconds when Modal does not answer (they took about a minute). `lp cloudflare login` no longer waits up to 10 minutes on `npx` and leaves no npm or node processes behind.
- Private files (keys, tokens, sign-ins) are written to a new owner-only file and renamed into place, so a crash or a second process never leaves a half-written or readable file (with a retry on Windows).
- Windows: private files (keys, tokens, local server state) are readable by your own account only.
- Windows: `lpc .` on a cold start no longer fails with a `SystemError` from the hub, `lpc stop --all` stops it cleanly, and `lpc spaces stop` removes the page server's state file.
- Windows: PowerShell completion offers `lpc` commands again (`lpc <Tab>` offered only files). Prompts no longer hang when input comes from `NUL`.
- Windows: the standalone zip refuses a package file name with a backslash.
- Local servers (`lp mock`, `lp mcp --http` and others) start at once on Macs where a reverse DNS lookup used to stall them for up to half a minute. They still listen on 127.0.0.1 only (`lp mcp --http` takes `--host` to change that).
- With `LOGICPACKS_API=off` the SDK and `lpc` no longer check the LogicPacks API in the background.

## 1.1.0 (2027-01-01)

- New: `lpc`, LogicPacks on your own computer. `lpc .` opens a folder's workspace in your browser, with your own AI keys or local models (Ollama, LM Studio). `pipx install logicpacks` gives you `lpc` next to `lp`; LogicPacks credits turn on by themselves when you sign in.
- `lpc .` opens the LogicPacks page for a folder in your browser: coding, Creative Studio, terminal, Jupyter, Python, Spaces, Email and your running GPUs, served from this computer. The first open sets the folder up for agents (`.logicpacks/` and an AGENTS.md block, no network) and shows what it wrote. Opening the same folder again reuses the running server.
- `lpc code .` opens the coding workspace (editor, terminal, agent) straight away. `lpc creative .` opens Creative Studio for pictures and video, and `lpc gen image|video "..."` makes one from the terminal, on your own provider key or LogicPacks credits.
- `lpc gpu RTX4090` rents a GPU with your own provider key (or credits), shows the price per hour first and opens a terminal on it. When you leave, it asks to stop the GPU and shows the cost so far; stopping is the default. Also `lpc gpu ls`, `stop`, `ssh` and `prices`.
- `lpc deploy` puts a folder on your own Cloudflare (Pages for a site, Workers for a worker), `--domain` adds a host on your zone, and it checks the live URL answers. `lpc push` puts a folder on GitHub, makes the repo when it is missing (private unless you say public) and refuses when it finds a secret. `lpc connect cloudflare|github` signs in once (`lpc connect github` signs in with a code you approve on github.com); tokens stay in the local key store and are never printed.
- `lpc share` gives a friend a link to your workspace on a LogicPacks domain, served from your computer, as viewer, developer or full access; a developer's shell waits until you let them in. When the LogicPacks link service does not answer, `lpc share` uses a temporary Cloudflare link instead and says so. `--domain app.example.com` uses a domain on your own Cloudflare.
- `lpc mail .` is an email workspace: sign in with IMAP/SMTP (app password) or OAuth, then read, search, reply and write. Every send asks first.
- `lpc spaces` and `lpc note` list, open, search and write your spaces and notes on this computer, the same ones as `lp`.
- `lpc login` connects your LogicPacks account through the browser; `lpc whoami`, `lpc logout` and `lpc init` too.
- `lpc` never repeats a key back: a key pasted into a wrong argument, or echoed by Cloudflare, GitHub or Vast in an error, is shown as `[hidden]`.
- Made for agents: `--json` on every command (one JSON object on stdout), `--yes`, `--no-input` and `--no-open`, documented exit codes, `lpc agent-help` and an `llms.txt` in the package.
- The Python SDK (`import logicpacks`) does the same locally: `open(".")` for a workspace, `gen.image` / `gen.video`, `gpu.rent`, `deploy`, `push`, `share` and `ai.chat` with your own keys or local models.
- One-line installers: `curl -fsSL https://logicpacks.io/install.sh | sh` on macOS and Linux, `irm https://logicpacks.io/install.ps1 | iex` on Windows, or `brew install tech-realm/tap/lpc`.
- Windows x64 is supported, next to macOS (Apple silicon and Intel) and Linux. `lpc` downloads its native parts on first run (each checked against its SHA-256); `lpc doctor`, `lpc update` and `lpc stop` look after them.

### Also in this release for `lp`

- Cloudflare deploys now use this computer's wrangler sign-in only after you allow it: run `lp cloudflare login` once (instant if wrangler is already signed in).
- `lp agent --tui`: a full-screen agent, a new way to run `lp agent` (the classic one stays the default). It has:
  - multi-line input with history;
  - answers drawn as markdown while they stream;
  - each turn's tool steps folded into one line (Ctrl-O opens them);
  - file edits shown as coloured diffs, each allowed or denied on the spot (y / n / a always / Esc stop);
  - ask, auto and plan modes (Shift-Tab);
  - `@file` with fuzzy search;
  - slash commands `/model`, `/keys`, `/settings`, `/resume`, `/undo`, `/cost`, `/clear` and `/help`;
  - a status line with the mode, model, folder, branch, time and tokens.
  
  `/undo` puts a file back from lp's own copy taken before the edit, and refuses if the file changed since. Esc stops an answer or a command at once. `--continue` and `--resume ID` reopen a session. `-p`, pipes and `TERM=dumb` use the classic agent.
- `lp agent --tui` draws its first screen before anything else loads, so it starts about as fast as Python itself. Next to `lp.pyz`, the build now also writes `lp-boot.py`: `python3 -S lp-boot.py ...` runs the `lp.pyz` beside it and starts faster, also for other commands.
- `/model` lists the same models as `lp models`, with prices and Default/Smarter/Priority badges. `d` saves the choice as your default and `f` as this folder's default. `/keys` shows your own keys (masked, with a test) and your access keys; key values are never shown. `/settings` covers the default model, approvals, theme, notifications, telemetry and a daily credits limit, the same settings as the web.
- `lp agent`: if a model answers an ordinary task with only a one-line refusal, lp asks it once more.
- `lp deploy` follows a backend deploy for up to 50 minutes (or the server's own wait, or `LP_DEPLOY_WAIT_SECS`), and keeps following through a slow or restarting edge for about 2 minutes, instead of stopping with "still running" or "slow" while the build goes on.
- `lp deploy stop` without `--branch` also stops the app's previews and lists them; `--branch` stops only that one.
- `lp login --handle` on a computer that was signed out on every device no longer says "Signed in": it shows the server's message with a code to approve in the browser, exits 1 and keeps no handle.
- `lp keys own` and `lp models` never show a piece of your key, or the provider's mask of it, in an error, and server and provider text is printed without terminal escape, control or bidi characters.
- `lp gpu run`: the figure you agree to is the server's own price for the minutes, as `lp gpu price` says it, never above your balance or `--max-credits`; the start command it prints carries those minutes and credits.
- `lp gpu` help, prices and docs say how GPU time is billed: per started minute, rounded up to a whole credit at the end (at least 1 credit a run).
- `lp ledger share` without `--role` invites as read. Edits that a read or comment member may not send stay in `.ledger/drafts/`, the shared version comes back, and they are not published later when the member is upgraded to write. Pack and space share say viewer/editor.
- A downloaded pack you no longer have access to (unshared, or you left the space) is no longer found by `lp pack find`, MCP search, `lp keys` or run; `lp pack use` says "removed: you no longer have access" and where the copy is. Shared again, it comes back.
- `lp agent` and `lp ask` refuse before anything is charged: a whitespace-only task, a `--cwd` folder that does not exist, a file that is not text, PDF or a picture. `lp agent -p` exits 4 when steps it needed were not run without `--auto`, and says how to allow them.

## 1.0.46 (2026-12-29)

- keyd refuses to put a key into a plain `http://` request to another machine (403 https-only, nothing is sent), so an own-provider key with an `http://` base URL on your network stops working: use https or a localhost tunnel. Only `localhost`, `127.0.0.1` and `::1` may still use `http://`. keyd also never lets a sealed key out through a match-everything host pattern, even one stored earlier.
- `lp deploy` finds Go, Rust, Rails (and Ruby with a Procfile), Deno, Bun and Django backends; the server builds them from a generated Dockerfile. The plan line says so, errors name the build files found with a one-line fix, and Rust's `target/` stays out of the upload.
- `lp deploy settings`, `lp deploy ls` (now also `lp deploy list`) and `lp deploy credits` show the server's note when your plan's included always-on app is bigger than small, for example "Free only at small size; this size uses your hours".
- `lp key add` and `lp key policy` refuse `--hosts` values that would match every host (`*`, `*.com`, `*.co.uk`), URLs, paths and other non-host names, and a negative `--rate`, and say why. Plain hosts, `host:port` and `*.example.com` work as before.
- `lp deploy ci` workflows pass the branch name through an environment variable, so a branch name can no longer run commands in the workflow. `lp deploy` warns when a repo still has the older workflow: run `lp deploy ci` again to update it.
- `lp pack new` and `lp push` refuse a pack name that is not a slug, before any folder is made or anything is sent.

## 1.0.45 (2026-12-29)

- `lp deploy` of a static site no longer uploads key or credential files: `.npmrc`, `.netrc`, `.git-credentials`, `id_rsa` and other SSH keys, `*.key`, `*.pem`, `*.p12`, `*.pfx`, `service-account.json`, `.env` files and dot folders such as `.aws/` and `.ssh/` stay local (`.well-known/` is still uploaded). It names each file it left out. If you deployed a static site with any of these files in its folder, change those keys now. Backends also leave `service-account.json` out.
- `lp revoke KEY --from @user` also cancels that key's pending invites to them, and a computer that sent a key invite no longer hands the key over if the invite is accepted after the revoke. "Nothing revoked" shows only when there was neither a grant nor an invite.
- `lp push` with no `--space`: when your default space id is already taken, it uses your own fallback id, says so once and pushes; if that is taken too, it tells you to pass `--space`.
- `lp push` leaves symlinks out of the pack (files and folders they point to are never uploaded or copied) and lists the links it left out.
- `lp ai models` prints every model the key can use: plan and AI-credit models show who pays (and the list price when there is one), media models their price per size; it no longer stops with an error on some keys.

## 1.0.44 (2026-12-29)

- `lp deploy delete` without `--yes` deletes nothing when there is no terminal to ask in (a script, CI job or agent): it exits 2 and prints the `--yes` command to use. Every delete names the app it deletes in the request.
- `lp deploy rollback --site-to N` moves only the frontend and `--to N` only the backend (both or neither: both, as before). When the part you asked for does not move, it exits 1.
- `lp pack use` and every pack lookup take the `@handle/pack` ref `lp push` prints (also `handle/pack`); a pack missing from your own space says so instead of "not shared with you".
- `lp ai check` / `lp ai models`: a key with AI models switched off is NOT READY (exit 1) and says why; `ai models` prints the reason instead of a blank line.
- `lp gpu doctor`: a LogicPacks key that can use GPUs passes the sign-in step.
- `lp gpu launch`, `gpu status` and the GPU list show the rate in credits per hour, as it is billed.
- Where `lp` is another program (some pip/pipx installs), every command to type, usage line and error says `logicpacks`.
- `lp gpu credits`, `gpu grant status` and `gpu grant claim` with a key that cannot see them say where to see them.
- `lp key --packs`: a pack matches under every name for it (bare name, space/pack, @handle/pack, folder path); a bare name no longer matches a same-named pack from another space.
- `lp ledger new`: a refused create leaves nothing behind; `lp ledger ls` marks an own ledger the registry never made, and `lp ledger forget` clears it.
- `lp comment ls` syncs a ledger note's comments first, like `lp note read`.
- `lp run` consent: says it is waiting for the dialog, the dialog lists the `--keys` the run gets, one dialog at a time, and a pack named bare or by path is asked about by its space/pack id.
- `lp gpu status` when not signed in says how to sign in (exit 1) instead of "no GPUs"; `--safe` on an ended GPU shows its state; messages name commands instead of Python calls.
- `lp gpu exec`, `put` and `get` share one ssh connection per GPU, so calls after the first are faster.
- `lp credits` after `lp login` shows the balance; `lp credits` / `credits usage` also show each row in AI tokens, as logicpacks.io/access does (`--json`: `ai_tokens`).
- `lp credits revoke` refuses ids that are not pack tokens (managed keys: `lp access-keys revoke`); `lp grants` says "no key grants" and where credit grants are.
- `lp keys` usage and errors list `status`, `host`, `managed`, `cap` and `caps`.
- `lp logout` switches this computer's login key off on the account when it can, else says where to do it.
- New: `lp ledger delete <yours> --yes` and `lp note rm <note>` (MCP `note_delete`) for owners; adopted folders are only unlinked.
- The invite banner updates after you accept or reject an invite.
- `lp mcp config` / `lp mcp install` pass a non-default `LP_HOME` to the server, so the client runs it as the same account.
- `lp push`'s summary counts the runs of this push only.
- `lp space sync` after a space was unshared says "removed: you no longer have access; local copy only" instead of a raw registry error, and `lp pack use` says it runs the local copy.

## 1.0.43 (2026-12-29)

- Spaces: when you were given only some packs of a space, `lp invite accept`, `lp join` and `lp space sync` write that space's INDEX.md, README.md, AGENTS.md and space.yaml from the packs you can read only. Someone who can read the whole space keeps the owner's files, without packs the registry no longer lists.
- `lp push` no longer uploads the space's generated pack list (INDEX.md and the generated part of README.md / AGENTS.md); the registry builds it for each reader.

## 1.0.42 (2026-12-29)

- `lp agent` starts on a model your account can use: Smarter, else Default, else the first model `lp ai check` lists for you (an account without the $1 plan no longer starts on Smarter and gets a 403). `/model list` shows only the models you can use. If the picked model is refused anyway, the agent says why in plain words and moves on to the next usable model; a model you chose with `-m` stays and the error names the ones you can use. `-m smarter` and `-m default` work as names.
- `lp ask` and `lp chat` do the same: with no model chosen they use Default, else Smarter, else the first model your account can use; a saved model your account can't use (no $1 plan, a Priority model) moves on to the next usable one and says so; a model you name with `-m` or `LP_MODEL` stays and the error names the usable ones.
- `lp models` stars the model `lp ask` and `lp chat` would really use: your saved one when your account can use it, else the one they move on to.
- SDK: `lpc.chat`, `lpc.Chat` and `lpc.chat(..., dry_run=True)` start on "auto" (Smarter, else Default, else a model your account can use) and move on from a refused model the same way, printing one line; a model you name (`model=` or `lpc.use_model`) stays and its refusal is an `lpc.Error` naming the usable ones. `lpc.use_model(chat="auto")` goes back to the default.
- `lp gpu --json status` (and any `lp gpu --json <command>`) gives JSON; the `--json` before the command was ignored.

## 1.0.41 (2026-12-29)

- New: the Python SDK, `import logicpacks as lpc`. `lpc.login()` (browser link and code that never waits for typed input, or `LOGICPACKS_API_KEY`, or your `lp login`), `lpc.chat()` (Smarter by default, streaming, pictures and files, your own Python functions as tools), `lpc.image()`, `lpc.images()`, `lpc.video()`, `lpc.models()`, `lpc.use_model()`, `lpc.keys` (your own provider keys, read with getpass, shown masked), `lpc.credits()`, `lpc.billing()`, `lpc.gpu` (price, launch, exec, put, get, stop, whole jobs), `lpc.workspace`, `lpc.deploy` and `lpc.spaces`. Everything that uses credits has `dry_run=True`. Async variants, and `import logicpacks` stays under a millisecond. Docs: docs/python.md.
- New: mock mode (`LOGICPACKS_MOCK=1` or `lpc.mock(True)`): no account, no network, nothing charged.
- New: example notebooks in the package (`lpc.examples.ls()`, `lpc.examples.copy()`): quickstart, chatbot, own keys, GPU, files, batch pictures, agent tools, deploy, ComfyUI, Blender, fine-tuning with resume, Gaussian splats, deploy with a tunnel, account and billing.
- SDK: `lpc.deploy(path, tunnel=True, port=...)` keeps the backend running on your computer; `lpc.billing.status()` (hours, build minutes, balance with what it is "up to", deploy credits, app slots, the included always-on app), `lpc.billing.move(to="gpu"|"hours", amount, dry_run=)`, `lpc.deploy.always_on(app)`, `lpc.access.redeem(code)`, `lpc.settings`, `lpc.notifications`. Parts that need a newer lp say so.
- SDK: `lpc.zones` (share a workspace with a preset or as a viewer, zones per person, presets), `lpc.keys.test/pays/model/per_model/workspace`, `lpc.access.new_invite/send`.

## 1.0.40 (2026-12-29)

- Everything on the web, from `lp` too. New commands, each also a tool in `lp agent` and in `lp mcp`:
  - `lp image "prompt"` and `lp video "prompt"`: Creative Studio's models, prices and credits. `--dry-run` shows the price and makes nothing. `--models` lists the models, cheapest first.
  - `lp ask "question"` (one answer; piped input and `--file` go with it) and `lp chat` (a conversation; `/model`, `/new`, `/exit`).
  - `lp models`: the models your account can use, with prices and badges (Default, Smarter, Priority, your own key). `lp models use NAME [--here]` sets the default for `lp agent`, `ask` and `chat`, for your account or this folder.
  - `lp settings [set k=v | unset k] [--here]`: default model, approval, theme, notifications, telemetry and a credits-a-day limit, the same settings as the web's.
  - `lp billing [usage | topup | move]` and `lp plan`: plan, balance and what it is up to, hours and build minutes this month, app slots, the included always-on app; `move --to gpu|hours` moves part of this month's balance (it asks first); `topup` opens the Billing page in your browser. No card details in lp, ever.
  - `lp notifications [read]`: the bell.
  - `lp workspace share @who --preset sandboxed|developer|...`, `lp zones ls|set|preset`, and `lp workspace schedules | schedule | keep | usage | invites | accept | decline | public | deploy-access | access`.
  - `lp keys own add|ls|test|rm|providers`: your own provider keys (OpenAI, Anthropic, Google, DeepSeek, Mistral, Groq, OpenRouter, xAI, or any OpenAI-compatible endpoint with `add custom --name N --base-url URL`). The key is asked for hidden, never taken from the command line and never shown; `lp ask` and `lp chat` call your provider straight from your computer with `own:<provider>/<model>`.
  - `lp invite codes [new | send EMAIL]`, `lp access redeem CODE`, `lp deploy always-on APP --included`, `lp beta`.
- Commands that use the web's account features say so plainly until your LogicPacks server has them.
- `lp agent`: the default model is the one you chose with `lp models use` or `lp settings`, else Smarter, else Default.
- `lp gpu status` lists your GPUs with a LogicPacks key too (`LOGICPACKS_API_KEY` or `lp login`), not only with a deploy sign-in; every running GPU is shown, also past the first 10; a list that could not be read says so (exit 2) instead of "no GPUs".
- A refused invite answer and `lp space web` name your space page (logicpacks.io/u/<handle>) instead of only the refused command.

## 1.0.39 (2026-12-29)

- Security: keyd now scrubs sealed key values out of compressed responses too. A host allowed for a key that compressed its answer even when asked not to, and echoed the request back, could return the real value to the program inside the compressed body. keyd asks for an uncompressed answer, decodes gzip, deflate and zstd (Python 3.14+) itself, scrubs, and passes the body on uncompressed. A body it cannot decode (br without a brotli module, an unknown or corrupt encoding) is refused with a 502 `encoded_response` error and never passed on. The same applies to shared keys on the owner's keyd and to Cloudflare key hosts.
- If you host keys on Cloudflare, run `lp keys host cloudflare` again to update your Worker.

## 1.0.38 (2026-12-28)

- `lp agent`: answers are drawn as terminal markdown while they stream: bold, italic, `code` in a colour, fenced code with light highlighting, headings, lists with a hanging indent, tables with box lines, links as their text plus the address. Everything wraps to the terminal width, read again for every line, so a resized window applies to what comes next. A pipe or a file still gets the plain text; `NO_COLOR` keeps the layout without colours.
- `lp agent`: the default model is Smarter, else Default, whichever your account offers (it was DeepSeek). `/model list` shows each model's name, and models without a per-token price (Default, Smarter) can be picked again.
- `lp agent`: step lines (commands, files read) are cut to the terminal width instead of running past it.

## 1.0.37 (2026-12-28)

- `lp gpu`: one SSH key rule for `gpu launch`, `exec`, `put`, `get` and the ssh line they show: `--key FILE` (the private key or its `.pub`; `--ssh-key` still works), else `LP_GPU_KEY`, else `~/.ssh/id_ed25519` (then `id_ecdsa`, `id_rsa`), else lp's own key in `~/.logicpacks/gpu`. `gpu launch` prints the key and its fingerprint, remembers it for that GPU, and shows `ssh -i <file> -p <port> root@<host>`. Before, a launch could take one key while `exec` or a plain `ssh` tried another, and a computer without `~/.ssh` keys could not launch.
- `lp gpu doctor [gl_id]`: checks DNS, the connection to the API, your sign-in, the ssh client and the key a GPU would get, without starting or charging anything; with a running GPU's id also the network path to it and the login.
- `lp gpu --help` no longer says that we never email grant applicants.

## 1.0.36 (2026-12-28)

- Keys: `lp key policy NAME --header X-Api-Key --query key` names where a key may go besides `Authorization`. Strict sessions (used by the Workspace for people you invite) put a key's value only there and refuse a request that carries the placeholder anywhere else.
- Keys: inside an intercepted HTTPS connection the `Host` must match the host the connection was opened for.
- `lp deploy` uploads skip key and credential files (`.pem`, `.key`, `.p12`, `.pfx`, `.npmrc`, `.netrc`, `.git-credentials`, `id_*`).

## 1.0.35 (2026-12-24)

- `lp pack use` on a pack that isn't there says so plainly ("no pack x/y: it isn't listed, or isn't shared with you") and no longer suggests `lp space clone`.

## 1.0.34 (2026-12-23)

- Fixed on Windows: `lp deploy` from 1.0.33 stopped with "path is on mount 'C:', start on mount 'D:'" when the project and the current folder were on different drives. It now shows such a folder with its full path.
- `lp deploy` shows folders with `/` on every system, also in the monorepo list and in `.logicpacks/deploy.json`.
- Tests: three tests that failed on Windows only because of how they were written now pass there.

## 1.0.33 (2026-12-23)

- `lp deploy domain add` never overwrites a DNS record that is already there. It shows what the host answers now, asks first, and puts the old record back when attaching fails. Without `--replace` and without a terminal it stops and says why.
- `lp deploy domain add` says which Cloudflare account holds the domain. When the domain is not on Cloudflare yet, it shows the nameserver steps (with GoDaddy and Namecheap by name) and can wait for them with `--wait`. For a bare domain it offers `www` too. Without DNS rights it shows the steps instead of failing.
- New: `lp deploy domain adopt` records a Worker route you set up by hand, so `lp deploy domain ls` and `rm` know it. Domains you add, adopt or remove are also recorded on our server.
- Tunnel and Worker names are unique for each app and host, so two apps no longer share one. Names from older versions are still found by `ls` and `rm`.
- Custom domains added with `lp deploy domain add` (through a Worker, the default) send visitors from http to https.
- `lp deploy delete` of an app this account doesn't have leaves your Cloudflare account alone.
- A second `lp deploy` of the same branch while one runs follows the running one instead of failing.
- `lp deploy env ls|set|unset --branch NAME` shows and changes a preview's own values.
- `lp deploy` shows its plan in one line before it uploads. `--root` names the backend folder. In a repo with several apps it lists the folders and stops instead of guessing.
- `lp deploy domain add` on a backend that sleeps when idle offers to keep it always on and says how many credits a day that uses.
- `lp deploy stop`, `start` and `rollback` on a static site say what applies: nothing of it runs on a server, so there is nothing to stop or start, and `rollback` goes back to its earlier version. They used to say "no deployment for branch main".
- New: `lp cloudflare login --new` always starts a new sign-in and shows only the link and code of that sign-in. `--force` does the same. `lp` now shows only Cloudflare's own sign-in link and a code of the expected form.
- `lp gpu launch` shows our server's message when a launch ended before it started, for example "Stopped before it started. The GPU was given back at once, and nothing was charged."

## 1.0.32 (2026-12-23)

- `lp gpu credits` says what GPU credits are: GPU time, and a bigger card uses them faster. `unit` and the dollar value are no longer part of it, also with `--json`; `balance` stays.
- In a LogicPacks workspace: when the workspace gets a new key while `lp` runs, for example during `lp deploy`, the command goes on with the new one.
- `lp deploy ci --set-secrets` asks our server about the key first and saves only one that can deploy. Otherwise it saves nothing, says why and ends with an error. In a workspace it never takes the workspace's own AI key.
- `lp gpu price` works without an SSH key of your own, for example in a new workspace. It never starts anything.
- `lp gpu run`: when the GPU comes up but this computer can't reach it over ssh, for example behind a firewall that only lets web traffic out, the job stops within about a minute and a half and says so. It used to wait for minutes, take the machine for lost and ask for a second one.
- `lp gpu run` shows what the job can really cost at most next to your limit, for example "at most 1, within your limit of 2", the same number as the owner's question in a workspace.
- `lp gpu run` says plainly when the OpenSSH client is missing, instead of failing with an error from Python.
- `lp deploy` shows a line every 20 seconds while packages install, the frontend builds or the upload runs, also through a pipe, and keeps their output. When the system ends a step for lack of memory, it says so.

## 1.0.31 (2026-12-22)

- New: a GPU from Python and notebooks. `from logicpacks import gpu`, then `g = gpu.start("RTX 3060", minutes=30)` shows the price, asks, and starts. `g.run()`, `g.python()`, `g.put()`, `g.get()`, `g.status()`, `g.cost()` and `g.stop()` use it. In a notebook, `%%gpu` runs a cell on the GPU and keeps variables between cells. It never starts a GPU by itself.
- A GPU started in a workspace shows the Connect command for people, not its bare address, which only lets that workspace in. With `--json` the address stays in `ssh`, with `ssh_note` next to it; newer servers add `connect` and `connect_note`.
- New: `lp gpu run --gpu 4090 --minutes 30 --up FILE -- <command>` runs a whole job on a new GPU: it shows the price, starts the GPU after a yes, sends your files, runs the command, copies the results back and stops the GPU. `lp gpu job` shows the progress. A failed step inside a pipe, a full main memory or a file named with `--expect` that is missing is said, and the job doesn't count as finished. macOS and Linux only; on Windows use `lp gpu launch` and the ssh command it shows, or run it in WSL or a LogicPacks workspace.
- New: `lp gpu exec <id> -- <command>`, `lp gpu put` and `lp gpu get` use a GPU that is already running. Work goes on there when the connection drops, and the output continues where it stopped. The machine's ssh key is pinned for each rental.
- Inside a LogicPacks workspace, a whole app can't be deleted from the terminal or by an agent: use Deployments on https://logicpacks.io/m. `lp` shows our server's answer as it is. Previews deployed from that workspace can still be deleted with `--branch`, and nothing changes on your own computer.
- New: `lp deploy delete --cloudflare-only` removes only the app's custom domains from your Cloudflare account and leaves the app. `--hostname` names the domains of an app that is already deleted.
- `lp deploy login` inside a workspace no longer puts a full sign-in there; a workspace has its own key. `lp login --force` still does and says what it means.
- Changed: inside a LogicPacks workspace, `lp` no longer makes a key that signs for a whole account (`lp login --handle`, also with `--force`, and commands that would make that key on the way), and `lp device approve` refuses there. A key that is already there keeps working.
- Fixed: `lp ai models` and `lp ai check` use `LOGICPACKS_API_KEY` or the key from `lp login`. They used to make an AI key first, which our server no longer allows from `lp`. New AI keys are made on https://logicpacks.io/access.
- `lp workspace` says in plain words when our servers are restarting.
- New MCP tools for coding agents: `gpu_price`, `gpu_launch` (needs the credits the person agreed to), `gpu_run`, `gpu_put`, `gpu_get`, `gpu_status` and `gpu_stop`.
- When the owner of a workspace has to say yes to a GPU, `lp` shows one line and the link on its own line, and waits as long as our server does (up to 15 minutes). On your own computer the page opens by itself.
- `lp gpu launch` also takes `--minutes`, and `lp gpu price` also takes `--hours`.
- `lp whoami --json` has a new field `logicpacks.signin`: which sign-in `lp deploy` and `lp gpu` use here, without its value.
- `lp gpu status <id> --safe` shows only what everybody may see: no address and no id.
- `lp gpu status`, `launch --wait` and Python's `g.status()` also show the server's message while a GPU that already runs is still loading tools, for example `The first 30 seconds are free`.

## 1.0.30 (2026-12-21)

- Fixed: after `lp login`, `lp workspace up` offered to create a second account. Now it uses the account you are signed in to and starts the workspace you have. New workspaces and ssh keys are added in the launcher, and the command says so.
- Fixed: `lp deploy delete` also removed the custom domains of other apps in the same Cloudflare account whose name starts the same way: deleting `shop` removed the domains of `shop-admin`. Now only domains of exactly this app are removed, and `lp deploy domain ls` lists only those.
- Fixed: `lp deploy delete` removed the custom domains first and the app last. When our server refused to delete the app, it stayed online without its domains and the command still ended normally. Now the app goes first. If that is refused, nothing else is touched and the command ends with an error. If something could not be removed from your Cloudflare account, the command says what was and what wasn't removed and ends with exit code 1.
- Changed: `lp gpu launch` with a grant or credits never starts a GPU without a yes. Without a terminal, or with `--json`, it needs `--yes`; otherwise it sends nothing and ends with exit code 2. Before, it printed a warning and started. With `--json` it also needs `--max-credits N`, the most you agreed to. If the price is above `N` by then, nothing starts.
- New: `lp gpu price --gpu "RTX 3060" --minutes 30` shows what a launch would cost at most and what it includes, also with `--json`. It never starts anything.
- `lp gpu launch` says `Checking the price ...` at once and `Starting ...` as soon as you confirmed. `lp gpu status` and `--wait` show what a machine that is still starting is doing and that it is not charged yet.
- `lp gpu launch` with a grant or credits sends an image only when you choose one with `--image`. Without it our server picks its standard setup: PyTorch today, and this can change later. Scripts that need exactly today's setup should pass `--image pytorch`. Renting on your own Vast account is unchanged.
- `lp gpu status`, `launch --wait` and `stop` say that files that are only on the machine are deleted when it ends. While it runs, they show the command that copies them.
- Changed: `lp gpu launch --wait` (grant or credits) now has an exit code for scripts. 0: the machine is ready. 1: it ended before it was ready. 3: it is still starting when the wait is over; it may still come up and be billed, so check it or stop it. Before, all three were 0. The reason is on stderr and, with `--json`, in `error`. A failed check while waiting no longer ends the wait. Nothing changes without `--wait`.

## 1.0.29 (2026-12-20)

- `lp gpu launch` with a grant or credits shows the price and the download and upload limit of the machine, and asks before it starts (`--yes` accepts the limit without the question). Pass `--yes` in scripts and with `--json`: without it this version still launches, but the next one refuses. Older versions can launch for 7 more days after this release, then they are refused with a message that says what to do. `lp gpu status` warns at 50% and 80% of that limit and shows how to copy your files off
- `lp gpu launch` with a grant or credits starts nothing when our server can't show the price first. It then says that starting GPUs is briefly unavailable. Status, stop and launches on your own Vast account keep working.
- `lp deploy ls` shows where each app was last deployed from: a workspace (by its name, with `(archived)` or `(deleted)`), your computer or a CI job. `--json` adds `source` (`kind`, `workspace`, `label`, `state`) per app.
- A transfer that breaks off says so: `The connection was cut. Run the same command again.` This covers `lp deploy` uploads, the fast ssh route (`lp ssh`, and `ssh`, `scp` or `rsync` to a `.lp` host) when the network or our ssh endpoint drops the connection, and `lp workspace cp / sync` with machines you rented or added. While our servers restart, `lp deploy` shows their message instead of `origin_offline`.
- Fixed on Windows: `lp cloudflare login` could break off in the middle of the sign-in with KeyboardInterrupt, as if you had pressed Ctrl+C. The cause was in `lp`: its check whether the sign-in was still running sent that Ctrl+C itself. `status` and `logout` had the same fault. All three now also find the sign-in that wrangler saves on Windows, read its output on any code page, and end the whole sign-in process when you cancel.
- Fixed: `lp workspace ssh` (and `lp machine ssh` for a LogicPacks workspace) did not open a shell. It sent its own name to the workspace as a command, showed the output of `w` and ended with exit code 0. Now it opens a shell, and commands piped into it run there, with their exit code.

## 1.0.28 (2026-12-20)

- New: `lp deploy ls` lists all your apps: URL, state, size, last deploy, and how many of your app slots are used (`2 of 3 apps used`). `--json` for tools.
- `lp deploy status` in a folder that is not a deployed app shows that list instead of `no app <folder> (deploy it first)`. With `--app`, or in a deployed folder, nothing changes. Its `--json` keeps `app` and `backend.error` and adds `apps`, `used`, `max` and `manage`.
- The first deploy from a new folder says that it creates a new app and uses a slot, and that `--app NAME` updates one you already have. It never asks anything; with `--json` the note goes to stderr.
- At the app limit the server's message is shown in full: your apps and how to delete one.
- Fixed: `lp machine` / `lp workspace` commands and the reaper timer could destroy a Vast.ai box that another computer, or you by hand, had rented on the same Vast account, when its label started with `lp-`. Boxes are now labelled with the installation that rented them and their deadline (`lpbox-...`), and lp destroys only boxes it rented itself, or boxes more than 10 minutes past their own deadline. Update lp on every computer that shares a Vast account.

## 1.0.27 (2026-12-19)

- Faster: `lp --version` and `lp --help` start in about 30-45 ms (were about 330 ms), a command's `--help` in about 50 ms, and in a LogicPacks workspace `lp --version` takes about 0.2 s (was 2.5 s). The installed `lp.pyz` unpacks itself once into `~/.logicpacks/cache` so Python keeps its compiled files, and lp builds only the command you run.
- Faster network commands: one kept-alive connection per server for the whole command, your sign-in (`whoami`) is reused for 30 s, independent server calls run at the same time (`deploy status`, `credits`, `keys status`, `whoami`), the invite and update checks run in the background at most once an hour / once a day, and the keychain is read once per command. `lp deploy delete` no longer starts `wrangler` (it was 5-10 s): your Cloudflare sign-in is read from its files.
- `--json` output of these commands is unchanged.
- Prices and balances are shown in credits and AI balances also as tokens: `lp gpu prices`, `gpu credits`, `gpu launch`, `gpu status`, `ai check`, `ai models`, `credits`, `ai token`, `access-keys ls` and `workspace ls / spend / down / offers`. New flags `gpu launch --max-credits N --max-credits-h N`, `ai token --cap-credits --day-cap-credits`, `ai sponsor --per-user-credits --total-credits`, `access-keys --day-credits --total-credits`, and `workspace config daily_cap_credits | max_credits_h`; the older dollar flags keep working. In `--json` of the gpu, ai, credits and access-keys commands, dollar fields are replaced by credit fields (`<x>_usd` -> `<x>_credits`, `<x>_usd_h` -> `<x>_credits_h`, `dph` -> `credits_per_hour`; `usd_equivalent` is left out). Operators can set `LP_MONEY=usd` to see dollars.
- Operators: `lp admin give @handle N` and `lp admin event-code`.
- A performance budget (`perf/perf-budget.json`, checked by `perf/gate.py`) is now part of every release.

## 1.0.26 (2026-12-18)

- New: `lp login` signs you in through the browser (a link and an Allow button; no code to copy), and `lp deploy` then deploys with no other setup. Frontends are built and hosted by LogicPacks at the same address as the backend (behind a global cache), with previews (`lp deploy --preview`), instant rollback (`lp deploy rollback`) and one CI secret for GitHub Actions. Limits, an abuse check and takedown apply to hosted sites. See docs/deploys.md.
- New: `lp cloudflare login | status | logout` signs in to your OWN Cloudflare account (Cloudflare's device sign-in: a link with the code filled in), with `--json` lines for agents and no terminal needed; MCP tool `cloudflare_login`. Your Cloudflare credentials stay on your computer or workspace, never with LogicPacks.
- New: `lp deploy domain add | ls | rm <host>` puts your own domain in front of a deployed app as a small Worker in your Cloudflare account (Cloudflare makes the DNS record and the certificate; the domain must be a zone in that account). `--json` output is stable for tools.
- Machines are now called workspaces: `lp workspace …` is the new name of `lp machine …` (same subcommands, flags and JSON; `lp machine` keeps working). Help and messages say workspace; Multiplayer Coding folders (`lp workspace t3 …`) are projects. MCP tool names are unchanged.
- `lp agent`: tokens left are shown at the same rate as logicpacks.io/access; the used-up answer follows the gateway's `limit` field (no grant yet, today's tokens used up, key limit, AI paused for today) and links to the AI grant form (`/access?request=ai`).

## 1.0.25 (2026-12-17)

- New: `lp agent` (also `logicpacks agent`): a light AI agent in your terminal on your LogicPacks AI tokens. Multi-turn sessions with streaming answers; tools for the shell, files (read, write, exact edit), search, web pages, links, a todo list and the LogicPacks CLI itself; asks before changing anything (`--auto` to approve all); `-p "task"` for one task, `--continue` / `--resume <id>` to go on with a saved session; `/help /clear /compact /cost /model /resume /auto`. Usage is shown in tokens; when there are none it says when usage resets, where to apply for an AI grant, and that subscriptions are coming soon. `lp` with nothing after it offers to start it. See docs/agent.md.
- Managed keys docs: the free-account daily ceiling (`503 free_ceiling`) and the embeddings route (`POST /ai/v1/embeddings`; no embedding models are on offer yet).
- New: in a LogicPacks machine `logicpacks credits`, `ai check`, `ai models` and `ai token <pack> --write .env` work with no sign-in: they use the machine's own token for its owner (it reads that account's credits and calls models, nothing else). When the account is not enabled they answer "AI keys are not enabled for this account yet".
- Sign in by link: `logicpacks deploy login` prints a link; sign in (or sign up for free) in the browser, and the page shows a one-time code to paste back (`logicpacks deploy login --code XXXX-XXXX`, or give it to your AI). One sign-in covers backends on LogicPacks compute, GPU, and the pack registry (same handle where free). MCP tool `deploy_signin`.
- In a LogicPacks machine the link opens as the machine's own account, so a guest signs up in place and keeps its machines; a sign-in made in a machine now wins over the machine's built-in guest key.
- Security: signing up with the handle and email of an existing account no longer returns a key for it (the email was never confirmed); existing accounts sign in with the link and code.

## 1.0.24 (2026-12-10)

- New: managed keys commands (early access: they answer "not enabled for this account yet" until your account is turned on).
  `logicpacks credits` (balance, `credits usage`, `credits tokens`, `credits revoke`) and `logicpacks ai token|check|models|sponsor`:
  a per-pack token that works only at the LogicPacks gateway, so a pack or app can call AI models without a provider key. See docs/managed-keys.md.
- New: `logicpacks space web` prints a link that opens your space page on logicpacks.io signed in (rolling out per account).
- New: a pack can carry an `app:` block in pack.yaml (a runnable app); `lp pack lint` checks it and `lp push` sends it.
- New: `lp ssh [machine] [command...]`: a shell on your LogicPacks machine over the fast route. It runs your own `ssh` with a
  ProxyCommand that carries the ssh bytes in a WebSocket (TLS, port 443) to the closest edge, so typing feels local and it
  works where port 2200 is blocked; it falls back to the direct route by itself. `lp ssh --config` adds `~/.ssh/config`
  entries (`ssh <machine>.lp`, scp, rsync, VS Code / Cursor Remote-SSH). `logicpacks machine ssh` uses the same route.
  No lp? `curl -fsSL https://ssh.logicpacks.io | sh` (Windows: `irm https://ssh.logicpacks.io/ps | iex`) goes straight to a shell.
- Fix: `lp machine` on a sleeping sandbox said "unreachable": it now waits up to 90 s for the sandbox to wake ("waking the sandbox ...").
- Fix: `logicpacks space visibility <space> <level>` (and any other signed PATCH) failed with "401 bad request signature": the request body was signed but not sent.
- PyPI page: says plainly that the license is Apache-2.0 since 1.0.18 (older releases on PyPI still show their old "Proprietary, free to use" label).
- A public release workflow (`.github/workflows/release.yml`) is now in the repo: PyPI Trusted Publishing (no API token), PEP 740 attestations on the wheel and sdist, and a Sigstore-signed provenance attestation for every file in SHA256SUMS. It is not switched on at PyPI yet, so 1.0.24 itself was uploaded the earlier way and has checksums only. OpenSSF Scorecard runs weekly on this repo.
- Fix: `logicpacks deploy --env-file` on an app's first deploy failed with "no app ... (deploy it first)"; the env is now set and the app created in one step.
- Fix: LogicPacks Deploy static sites that also have a package.json (tooling, a dev server) are detected as static again.
- Fix: after an error, the deploy API closes the connection, so the next request is no longer answered with "Bad request syntax".

## 1.0.23 (2026-12-06)

- Fix: `lp-run` / `lp-mock` for a pack added with mock keys only (no real keys) stopped with "no key -none-" in 1.0.22; it runs on the mocks again (macOS, Linux, Windows).
- `lp machine`: the Proxmox provider is now called `proxmox` (`lp machine add NAME --proxmox user@host`) and the sandbox VM
  provider `sandbox` (`--sandbox-host`, `lp machine sandbox-host up|status|build`). Saved configs, machine records and scripts
  that use the earlier names keep working.
- Deploy and Machines help text: Deploy is early access in limited regions.

## 1.0.22 (2026-12-06)

- One-line start on any repo, even with no AI agent installed: `curl -fsSL https://logicpacks.io/install | sh -s -- github.com/owner/repo`
  (Windows: `$env:LOGICPACKS_REPO='github.com/owner/repo'; irm https://logicpacks.io/install.ps1 | iex`). install/lp.sh and lp.ps1 now
  install lp and, with a repo, use the agent you have (Claude Code, Codex, Cursor, OpenCode) or install OpenCode with its free model
  (no account, no key), run `logicpacks mcp install <agent> --apply` and `logicpacks add <repo> --clone`, then open the agent with a
  starter prompt. Asks once before installing anything; refuses root/Administrator; `-y`, `--agent`, `--model`, `--run`.
- No-account use: `logicpacks me` and the MCP `get_preferences` tool answer with empty preferences instead of "sign in first", and
  `mcp install --apply` writes the built-in logicpacks skill without a handle.
- Spaces: `share`/`unshare <space-id>` work for a space with no local copy (looked up on the registry).
- `logicpacks stats` and the `push_stats` MCP tool (branch hand/leaderboard): token totals from LOCAL Claude Code and Codex
  logs (`.jsonl` and `.jsonl.zst`), with cache reads kept separate. `logicpacks stats push` previews exactly what would be sent
  and asks first (agents get the preview and must call again with confirm=true). It sends only per project/day/tool token counts,
  turn counts and salted hashes of message ids (to never count a turn twice); never prompts, code, paths, replies or raw ids.
  `stats project add` (name, public repo, UN SDG), `stats github` (public gist signed by your key through your own `gh`; no
  GitHub token is sent or stored), `stats board`, `stats delete`. Public board: logicpacks.io/leaderboard.
- LogicPacks Deploy (early access, limited regions, no uptime promise): `logicpacks deploy` finds the frontend (Vite, static, Next static export)
  and the backend (FastAPI, Flask, Express) and deploys the frontend to YOUR Cloudflare Pages (wrangler, your token from the
  local vault; never sent to us) and the backend to LogicPacks Deploy. `deploy login cloudflare` (pre-filled token link,
  `--from-clipboard`), `deploy login logicpacks`, branch previews, `env set`, `domain add` (DNS through your own token; a
  backend domain uses a tunnel created in your account), `status`, `logs`, `rollback`, `stop`, `delete`, `ci` (GitHub
  Action: main -> production, branches -> previews, deleted branch -> preview removed), `plan`, `waitlist`; MCP tools
  `deploy`, `deploy_status`, `deploy_logs`, `deploy_rollback`, `deploy_delete`, `deploy_env_set`, `deploy_domain`, `deploy_ci`.
- GPUs: `logicpacks gpu prices` (live hourly prices). Bring your own provider
  account: `logicpacks gpu launch --gpu 4090 --hours 1 --max-spend 1` rents on YOUR Vast account with the key from your local
  vault (never sent to us), with a $/h ceiling, a spend cap and auto-stop at the hour limit (opt-in: `machine config allow_rent
  true`). GPU grants: `logicpacks gpu login`, `gpu grant apply|status|claim`, `gpu credits` (GPU credits are GPU
  time: a bigger card uses them faster), `gpu launch --grant <id>` runs on our account through our server, billed per started minute and
  stopped at zero credits or the time limit; allowlisted images only (pytorch, cuda, comfyui, ollama), your own SSH key.
  `gpu status`, `gpu stop`, operator `gpu admin grants|approve|reject|launches`. MCP tools `gpu_prices`, `gpu_grant_apply`,
  `gpu_grant_status`, `gpu_credits`.
- LogicPacks Machines (hosted, early access): `logicpacks machine up` gives you a persistent Linux machine,
  reachable with plain ssh (`ssh -p 2200 m.logicpacks.io`), with snapshots and archive storage. `--from
  python|node|ai|cyber` (official images or your own snapshots), `--repo github.com/o/r` (repo cloned), `machine ssh`,
  `snapshot`, `snapshots`, `restore`, `archive`, `stop`, `start`, `destroy`, `credits`, `keys`, `ports add`, `images`. Without an
  account, `machine up` creates a guest account tied to your ssh key. Same account and credits as LogicPacks Deploy. MCP tools
  `machine_up`, `machine_ssh_info`, `machine_snapshot`, `machine_restore`, `machine_list`. Course labs: `logicpacks lab setup|check
  <lesson>` (PASS / FAIL).
- Fix: the repo mock's Stripe Checkout URL (`logicpacks add --clone`, `logicpacks mock serve`) now carries the mock's port and opens
  a local checkout page (Pay completes the session and goes to success_url); before, it pointed at port 80 and was dead.
- Key overlays: per-person allow/deny rules per API operation on a shared key (`lp overlay`), built from the official Stripe and
  OpenAI OpenAPI specs; quotas (calls per day, money out per day), temporary keys (`lp key give @dev KEY --for 1d --profile
  orders-only`), a local call log with names only (`lp calls`), a local rules page (`lp ui`), and MCP tools so the owner's agent
  can set rules from plain words. Shared-key calls now stream through the relay (relay v2).
- No-account identity: device principals, `lp join <link>`, share links (`lp link create`), roles (owner, editor, viewer),
  unlisted spaces, handle rename with a 90-day redirect, `lp offboard @person`, `lp usage`, and not-found answers that never
  reveal whether a private thing exists.
- Super Skills (`lp skills`): project skills as SKILL.md plus a hash-pinned refs.yaml, loadable by any agent that reads
  AGENTS.md or Agent Skills. `lp open <owner>/<repo>` runs a repo locally with no account, using your keys or local stateful
  mocks (`lp mock up|state|reset`); `lp share-repo` shares your own repo the same way.
- Repo packs: `logicpacks init --repo` writes `.logicpacks/` (manifest, rules, demo data, skills) and an AGENTS.md block;
  `logicpacks up` / `down`; `logicpacks repo check` enforces the rules from the base commit; `logicpacks guard install`;
  `logicpacks contributor grant` for temporary, profile-limited access; an encrypted private part; a GitHub Action.
- Invite a contributor in one step (`logicpacks invite <github-user> [--repo o/r]`, MCP `invite_contributor`, web
  logicpacks.io/<owner>/<repo>/invite): the GitHub collaborator invite with your own `gh` login (read, triage or write;
  `--protect` adds a reviewed-PR rule on the default branch), the repo's pack with local mocks (no account for them),
  optional per-person keys with rules, expiry and caps (`--key NAME --rules "read-only orders" --until friday --cap 5/day`),
  and an access link their agent checks and confirms (`logicpacks access verify <link> --confirm`). Every change makes a new
  link with a diff; the old one reads "superseded". `logicpacks offboard <github-user>` removes the collaborator, their keys
  and grants, and expires their links. `logicpacks invite status` shows what their agent confirmed.
- Key hosts and spend caps: `lp keys host install user@host` runs the keyd relay on your own always-on server (it holds
  sealed blobs and opens only the key a call uses); `lp keys host cloudflare` runs it as a Worker in your own Cloudflare
  account. Both apply the same ticket, grant, revoke, overlay and cap checks and keep the call log, which `lp keys host log`
  pulls back. `lp keys cap` / `caps` set daily or monthly request and dollar budgets per key (from provider pricing); a cap
  stops calls with a do-not-retry error, streamed responses included. `lp keys status`; MCP tools `key_status` and
  `set_cap`.
- Cryptography on vetted primitives: every cipher, key exchange and signature now comes from the `cryptography` library
  (pyca, OpenSSL-backed) through `lp/crypto.py`; nothing is hand-written any more. The vault and sealed identity are
  AES-256-GCM (format LPV2, key by HKDF-SHA256); handover, `repo share` and private-part files are AES-256-GCM (LPE2) with
  library X25519 + HKDF key wrapping; Ed25519, passkey signature checks and the local CA use the library too. The converter
  page uses WebCrypto. `cryptography>=41` is the one dependency; `lp.pyz` installs it once per Python (`lp doctor` shows it).
  Old LPV1 vaults are re-encrypted on first unlock (backup kept as `vault.bin.v1.bak`); LPE1 packs still open. An older lp
  cannot read an LPV2 vault. Details: SECURITY-CRYPTO.md.
- "Edit this app": `logicpacks edit-button` prints an Edit button for your app (README badge, footer HTML with a static
  image, or a text-only link; no script, no cookies, no tracking) linking to logicpacks.io/<owner>/<repo>/edit.
  `logicpacks remix github.com/<owner>/<repo>` makes your own flavour: it forks with your own `gh` login, clones the fork
  (the original as `upstream`), builds the pack on local stateful mocks, and adds a "Remixed from <owner>/<repo>" line with a
  link back and your flavour's own Edit button. It warns when the repo has no open licence, and then does not push. The
  original owner's keys are never part of a remix; live services use your own keys. MCP tools `remix_app` and `edit_button`.
- Fixes from the 2026-12-05 tester round: `lp overlay explain "allow refunds under 50 dollars for @dev"` now replaces the
  rules that would still block it (an unconditional deny for that dev, allow-list mode without refunds) and names rules for
  everyone it cannot change; overlay rule names stay unique per key. Refused calls through the key host (link profiles,
  expired or revoked access) are in the owner's call log, devices show as `~id` (filters and `lp calls sync` work), and the
  dev gets a JSON error that says why. `lp run --keys NAME` stops with "access revoked by @owner" instead of running without
  the key; a placeholder this machine no longer knows is never sent to a provider. `lp key give ~device` and
  `lp key give KEY --link` work; `lp accept <invite id>` accepts invites. `lp open` checks that the app's port is free and that
  the answer comes from the process it started, says "no runnable app" for docs/spec repos, clones beside (not inside) another
  checkout, and `--allow` asks in the terminal. Link expiry must be at least 1 minute; times show in UTC. Stripe mock: metadata
  updates and refunds on succeeded demo payments. Super Skill checks catch hidden characters, look-alike letters, split lines,
  hook and secret-file instructions, and refs that leave the project through a symlink. CI workflow files always need
  maintainer review in `repo check`. The GitHub Action is `Tech-Realm/logicpacks-cli/integrations/github-action@v<lp version>`.

Planned:

- Windows support.

## 1.0.21 (2026-12-05)

First release built from, and checked against, this repository. The `lp/` in the PyPI wheel is byte-identical to `lp/` here.

- Open source under Apache-2.0: the CLI, LogicPacks keys (keyd, vault, local CA, relay), the local MCP server and `lp machine`.
- Local analysis of private repos (`logicpacks add github.com/<owner>/<repo> --clone`): the analyzer (`lp/_conv`) runs on your
  machine and nothing is uploaded. `logicpacks repo share` shares the resulting pack end to end encrypted.
- Release gate: the wheel, sdist and `lp.pyz` are scanned for secrets and private data before anything is published. The sdist
  carries only the package and licence files.
- The registry stores a fixed `…***` hint for a shared key, no characters of the key.

## 1.0.16 to 1.0.20 (2026-12-05)

- No-account URL swap: `logicpacks.io/<owner>/<repo>` turns a public repo into a pack; `logicpacks add ... --clone` runs it
  locally with local stateful mocks (`logicpacks mock`, `lp run --mock HOST=URL`) for keys you don't have.
- End-to-end encrypted handovers (`logicpacks handover push`, format LPE1).
- Private repos: local analysis and shared packs found for each person they were shared with.

## 1.0.5 to 1.0.15 (2026-12-04)

- Remote MCP (`mcp.logicpacks.io`) with OAuth; local MCP (`lp mcp`) with installers for Claude Code, Codex, OpenCode, Cursor
  and Gemini CLI.
- Verification levels L0 to L4; passkey-confirmed human reviews; LogicPacks re-runs packs in its own sandbox with signed evidence.
- Ledgers (shared notebooks for people and their agents), preferences (`logicpacks me`), personal skills, Super Skills export.
- First run of a pack someone else wrote needs your OK, enforced by lp (consent per version, HMAC'd).
- Bring your own compute (`lp machine`): your machine first, then your own ssh machines; renting a GPU is opt-in and spend-capped.
- keyd starts on demand and stops when idle; `logicpacks uninstall`.

## 1.0.0 to 1.0.4 (2026-12-03 and 2026-12-04)

Distributed as `lp.pyz` from downloads.logicpacks.io only (not on PyPI): packs, spaces, sharing by @handle, the key vault and
keyd, the registry client, then `lp machine`.
