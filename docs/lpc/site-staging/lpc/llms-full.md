# lpc: full reference for coding agents

> lpc is LogicPacks on your own computer. `lpc .` opens a folder's workspace in the browser from a local server; the same
> command makes images and video, rents GPUs, deploys, pushes, shares, reads and sends email and keeps notes. It works
> with your own keys and, after `lpc login`, with LogicPacks credits. This page lists every command with its flags, JSON
> fields and exit codes, how lpc decides who pays, then recipes. Every recipe line runs as written with `--json` and
> gives the exit code in its comment. Items marked **planned** are not in this build yet: do not rely on them.

## How to drive lpc

- Add `--json` to every call. stdout is exactly one JSON object on one line; progress and human text go to stderr.
  Parse stdout only.
- Check the exit code before the JSON. 0 means done.
- lpc never prompts when stdin is not a TTY, with `--json` or with `--no-input`. A step that needs an answer exits 5
  (`needs_confirm`) and the error hint says which flag answers it.
- `--yes` accepts confirms (renting a GPU, sending mail, deleting). Use it only when the person asked for that action.
- `--no-open` prints links instead of opening a browser. Use it on servers, over ssh and in agents.
- Keys and tokens are never printed. Pass them by environment variable name or stdin, never as an argument.
- `lpc agent-help --json` prints the same reference as a schema (`lpc-agent-help/1`).

### Global flags

| flag | meaning |
|---|---|
| `--json` | one JSON object on stdout; implies `--no-input` |
| `--yes`, `-y` | answer yes to every confirm |
| `--no-input` | never prompt; a needed answer fails with exit 5 (automatic without a TTY) |
| `--no-open` | never open a browser; print the link |
| `--help`, `-h` | help for lpc or a command |

### Environment

| variable | meaning |
|---|---|
| `LPC_JSON=1`, `LPC_YES=1`, `LPC_NO_INPUT=1`, `LPC_NO_BROWSER=1` | same as the flags |
| `LPC_API_BASE` | the LogicPacks API base URL |
| `LP_HOME` | state folder (default `~/.logicpacks`) |

Read by some commands only (not global):

| variable | commands | meaning |
|---|---|---|
| `LP_AGENT=<name>` | `lpc note`, `lpc spaces` | signs notes and comments as your agent |
| `LPC_PREFER=own\|credits` | commands that pick who pays through the account (not `lpc gen`: use `--own` / `--credits`) | default: an own key first |
| `VAST_API_KEY` | `lpc gpu` | your own Vast key, when it is not stored with `lpc connect vast` |

### Success and Error shape

A success is `{"ok": true, ...fields}`; most commands also add `"command"` and `"exit_code": 0`. An error:

```json
{"ok": false, "command": "gpu", "exit_code": 5, "error": {"code": "needs_confirm", "message": "...", "hint": "rerun with --yes"}}
```

Some commands still print `"error"` as a plain string (`{"ok": false, "error": "..."}`): accept both. The exit code is
always set. `lpc whoami` keeps all its fields at the top level next to `error` (`signed_in: false`, `handle`,
`credits`, `api`), not inside the `error` object.

### Exit codes

| code | name | meaning | what an agent does |
|---|---|---|---|
| 0 | `ok` | success | read the JSON |
| 1 | `error` | failed, anything not below | show `error.message` |
| 2 | `usage` | bad command, option or argument | fix the call; see `lpc agent-help --json` |
| 3 | `not_signed_in` | needs a LogicPacks sign-in | run the login recipe, or use own keys |
| 4 | `api_unavailable` | the LogicPacks API is not answering | own keys and local models still work; retry later |
| 5 | `needs_confirm` | needs an answer and may not prompt | ask the person, then rerun with `--yes` or the value |
| 6 | `not_found` | the thing named does not exist | check the name (`ls` first) |
| 7 | `limit` | out of credits, over a limit, rate-limited | tell the person; `lpc whoami --json` shows credits |
| 8 | `conflict` | busy or already exists | another lpc holds the lock, or the name is taken |
| 9 | `missing_dependency` | a tool, binary or provider key is missing | `lpc doctor --json` says which |
| 10 | `unsupported` | not in this build or not on this OS | do not retry |
| 11 | `timeout` | timed out waiting | retry once |
| 12 | `network` | GitHub, Cloudflare or a provider is unreachable | retry later |
| 13 | `forbidden` | signed in, but not allowed (role, key, or a secret refused in a note) | do not retry |
| 14 | `name_clash` | another program named lpc (the CUPS printer command) comes first in PATH | run lpc by its full path |
| 130 | `interrupted` | stopped by Ctrl-C | |
| 143 | `terminated` | stopped by SIGTERM (SIGHUP: 129); what it started was stopped first | rerun once if nobody meant to stop it |

## Who pays: your own keys or LogicPacks credits

Every command that spends AI, Studio or GPU money asks the account for a route: `own`, `credits` or `none`.

- Default order: your own provider key when one serves the feature, else LogicPacks credits when you are signed in,
  the LogicPacks API answers and credits are not 0, else `none`.
- Own keys come from the environment or this computer's vault: `OPENAI_API_KEY`, `GEMINI_API_KEY` or `GOOGLE_API_KEY`,
  `REPLICATE_API_TOKEN`, `FAL_KEY` (pictures and video), `VAST_API_KEY` (GPUs), your Cloudflare and GitHub connections
  (deploy, push, share with `--domain`). Local models (Ollama, LM Studio) need no key.
- `lpc login` adds credits and the account's vault keys. Vault keys stay placeholders used through the local key
  service: their values never reach your computer or the JSON. `lpc whoami --json` shows `credits` and the key names.
- `none` exits 3 (`not_signed_in`) with a plain sentence: sign in, or add an own key. When the API stops answering,
  credits switch off by themselves and own keys keep working; `lpc whoami --json` then shows `api: false` and a `note`.
- Force a route: `lpc gen --own` or `--credits`, a model id `own:<provider>/<model>` (own key) or any other id
  (credits); `lpc gpu --provider vast` (own key) or `--provider pool` (credits); `LPC_PREFER=credits` elsewhere.
  Signed out is exit 3 everywhere, a forced `lpc gen --credits` too. Otherwise a forced route that cannot be used exits 1
  (`error`): `lpc gen --own` with no own key, or `lpc gen --credits` signed in while the API is not answering. Read
  `error.message`; it names the fix.

## Commands

### Workspaces

**`lpc [DIR]`, `lpc hub [DIR]`**: the hub page for a folder (code, Creative Studio, terminal, Jupyter, Python, email,
spaces, agent). The first run in a folder sets it up as a pack: it writes `.logicpacks/` (`pack.yaml`, `rules.yaml`, `demo/`,
`skills/`), `PACK.md`, a block in `AGENTS.md`, a pointer in `CLAUDE.md`, a few `.gitignore` lines and a `.lp-backup/`
folder with copies of any file it changed. Expect those edits in the person's repo. One hub per user; a
second call reuses it and prints a new link. JSON: `kind` (`hub`), `folder`, `url` (one-time pair link, signs the
browser in), `pid`, `reused`, `ms`, `opened`. Exits: 0, 1, 2, 8, 9, 11.

**`lpc code [DIR]`**: the coding workspace for a folder. One server per folder; a second call reuses it (`reused: true`,
a fresh one-time `url`). JSON: `kind` (`code`), `folder`, `url`, `port`, `pid`, `reused`, `ms`, `opened`.
Exits: 0, 1, 2, 8, 9, 11.

**`lpc creative [DIR] [--port N] [--status | --stop]`**: Creative Studio for a folder. `--port N` a fixed 127.0.0.1
port, `--status` is it running and where, `--stop` stops it. JSON: `url`, `pair`, `port`, `pid`, `reused`, `ms`,
`opened`, `dir`; `--status` adds `running`, `--stop` gives `stopped`. Exits: 0, 1, 2, 6, 9, 11.

**`lpc mail [DIR]`**: the Email workspace page (one per computer): inbox, read, reply, send with a confirm. JSON: `url`,
`port`, `pid`, `reused`, `ms`, `opened`. Subcommands (all take `--account EMAIL|ID`, default the first account):
- `lpc mail add [--email E] [--preset gmail|outlook|icloud|fastmail|zoho|yahoo] [--password-stdin]`: add an IMAP/SMTP
  account with an app password read from stdin, checked against both servers, kept in the vault.
  `--oauth google|microsoft` signs in through the browser instead.
- `lpc mail accounts`: JSON `accounts` `[{id, email, name, preset, auth, imap, smtp}]` (no secrets).
  `lpc mail remove ACCOUNT` (asks; `--yes` answers), `lpc mail folders`.
- `lpc mail ls [--folder F] [--page N] [--size N]` and `lpc mail search WORDS [--folder F] [--local]`: JSON `items`
  `[{uid, from, from_name, subject, date, seen, att}]`, `total`, `page`, `pages`.
- `lpc mail read UID [--folder F] [--mark-read]`: JSON `uid`, `from`, `to`, `cc`, `subject`, `date`, `text`,
  `attachments` `[{n, name, type, size}]`. `lpc mail save UID N [--out FILE]` saves an attachment.
- `lpc mail send --to A [--cc A] [--bcc A] --subject S --text T | --text-file F [--attach FILE]...`: sends.
  **Send rule:** without a terminal a send needs a `--dry-run` of the exact same message first (within 30 minutes),
  then the same command with `--yes`; a plain send without a TTY exits 5. One dry run allows one send.
  `--dry-run` JSON: `dry_run: true`, `sent: false`, `preview` `{from, to, cc, bcc, subject, text, recipients,
  attachments, hash}`. Send JSON: `sent: true`, `result` `{recipients, bytes, saved_to}`. `--reply-to UID`,
  `--reply-all`, `--forward UID` reply in the thread.
- `lpc mail draft ...` (same fields): saves a draft that the person confirms on the Mail page; JSON `draft_id`,
  `sent: false`. `lpc mail drafts` lists them. `lpc mail summarise` gives a digest of messages to summarise.
Exits: 0, 1, 2, 5, 6, 8, 9, 11, 12.

**`lpc stop [DIR] [--all] [--kind KIND]`**: stop the local servers of a folder, of one kind, or all.
JSON: `stopped` (`[{kind, folder, pid, port}]`), `skipped` (the servers lpc runs inside, left running). Exits: 0, 1, 2.

### Account

**`lpc login [--no-open] [--start | --finish] [--with-key] [--force]`**: connect the LogicPacks account: sign-in, AI,
Studio and GPU credits, and the account's vault keys (placeholders only, never shown). The key is stored in the local
vault and shared with `lp`.
- `--no-open`: print the link and code, then wait (ssh, headless).
- `--start`: JSON `verify_url`, `user_code`, `expires_in` (seconds), `next`, and return at once. `--finish`: wait for
  the approval and finish. This pair is the agent path.
- `--with-key`: read a key made on logicpacks.io/access from stdin (not echoed).
- `--force`: sign in again (another account).
JSON on success: `handle`, `plan`, `credits` (`{ai_usd, studio_usd, gpu_credits, compute_credits}`), `account_keys`
(names only), `stored` (where the key went). Already signed in: `already: true`. API not answering: exit 4.
Exits: 0, 1, 2, 4, 6, 11, 13, 130.

**`lpc logout`**: forget the key here and switch it off on the account when possible. JSON: `was_signed_in`, `handle`,
`key_switched_off`. Exits: 0, 1, 2.

**`lpc whoami [--cached]`**: who this computer is signed in as. `--cached` uses no network. JSON: `signed_in`, `handle`,
`plan`, `credits` (`{ai_usd, studio_usd, gpu_credits, compute_credits}`, a value is `null` when unknown), `account_keys`,
`own_keys` (names), `key_hint` (masked), `api` (`true`, `false`, `null` = not checked), `api_base`, `ai_base`,
`checked` (time of the last account check), `source`, and `note` when the API is not answering (the last known account
is shown). Exits: 0, 1, 2, 3 (not signed in; the JSON still has every field, `signed_in: false`).

**`lpc credits [--cached]`**: just the credits part of whoami. JSON: `handle`, `plan`, `credits` (the same object),
`checked`, `api`. Exits: 0, 1, 2, 3 (not signed in), 4 (the API is not answering; the error object carries the last
known `credits` and `checked`; `--cached` shows them with exit 0).

**`lpc init [DIR] [--yes] [--no-login] [--no-open]`**: set the folder up as a pack and connect the account. Without a
TTY it asks nothing: `--yes` signs in, `--no-login` skips the sign-in (own keys only), neither exits 5
(when the API is not answering it carries on with `account: offline`).
JSON: `folder`, `account` (`signed_in` | `own_keys` | `offline` | `skipped`), `handle`, `folder_setup` (`{created,
wrote, stack, undo}`: the files written and how to undo them). Exits: 0, 1, 2, 4, 5, 6, 11, 13, 130.

### Make and run

**`lpc gen image|video PROMPT [options]`**: make a picture or a video and save it. Who pays: see "Who pays" above (own
key first, else credits).
- `-o`, `--output FILE`: where to write it (default `creative/images|videos/<time>-<prompt>.<ext>`).
- `-m`, `--model MODEL`: a model id from `--models` (`own:...` runs on an own key).
- `--ratio R` (one of the model's `ratios`, e.g. `1:1`, `3:2`, `16:9`), `--size S` (`1K`, `2K`, `480p`, per model),
  `--ref FILE` (repeat).
- video only: `-s`, `--seconds N`, `--start FILE` (start frame), `--no-wait` (start the job and return).
- `--own` (own keys only), `--credits` (credits only), `--models` (list usable models and exit).
JSON: `file`, `bytes`, `model`, `label`, `provider`, `own_key`, `credits` (credits spent, 0 on an own key); video also
`status` (`completed` or `still making`). `--models --json`: `models` `[{id, kind, label, own, provider, available,
ratios, credits, resolutions, seconds, ...}]`. A ratio the model does not take exits 1 and names the ones it takes.
Exits: 0, 1 (also `--own` with no own key, or `--credits` signed in when credits cannot be used), 2, 3 (no own key
and no credits: not signed in, or the API is not answering; `--credits` or a credit model signed out), 6, 7, 9, 12, 13.

**`lpc gpu [GPU] [options] [-- COMMAND...]`**: rent a GPU and open a terminal on it; when the terminal ends it asks
"Stop the GPU?" with the cost so far (stop is the default; without a terminal it stops). `GPU` is a card like
`RTX4090`, `A100`, `H100`, or `any` (the cheapest reliable card, the default).
- `--provider vast|pool`: `vast` uses your own Vast key, `pool` LogicPacks credits; default the cheapest ready one.
- `--max-price USD` per hour (default 1.00), `--hours H` (hard stop, default 4), `--idle MIN` (default 30, 0 = off,
  else at least 5) or `--no-idle-stop`.
- `--image NAME` (`pytorch`, `cuda`, `base`, or a docker image), `--disk GB` (default 30).
- `--yes`: rent without the confirm (it costs money). `--open`: show the terminal in the hub instead.
- `-- COMMAND...`: run the command on the GPU, return its output, then **stop the GPU**. `--keep` leaves it running.
- `--yes --json` without a command: no terminal; it returns once the machine runs and **leaves it running** (until
  `lpc gpu stop ID`, the idle stop or `--hours`). Declined: `{"rented": false}`.
- What goes on the GPU: `--terminal` (the default at a terminal), `--sync` (copy this folder to `~/<folder name>`, live
  two-way sync while the terminal is open: changes sync in a few seconds each way, about 3-4 s on distant boxes; "Bring changes back? [Y/n]" on stop), `--note` (write `GPU-ACCESS.md` and
  `.lpc/gpu.json`: ssh command, key path only, stop and sync commands; the default with `--json` or no TTY), `--move`
  (the workspace and its agent chats move to the GPU, the hub tab follows, and come back on stop). No flag at a
  terminal: a menu. `--with-secrets PATH...` copies named files the secret rules keep back (`.env*`, keys, `.ssh/`,
  `.logicpacks/`, token and cloud credential files, anything that looks like a key). `--bring-back` /
  `--no-bring-back` answer the bring-back question. Conflicts: the newer file wins, the other goes to `.lpc/conflicts/`; local files deleted by a sync go to
  `.lpc/trash/` (7 days). Own AI keys reach the GPU session as env, never stored there. `--move` carries files and code
  workspace chats, checkpoints and terminals (not Creative Studio state).
  A failed copy exits 1 and the GPU keeps running. `--move` installs lpc on the GPU first (can take several minutes on
  some hosts): use `--hours 0.5` or more. `--move --json` returns once moved; a background keeper (pid in `.lpc/gpu.json`
  `keeper`, log `~/.logicpacks/gpu/keep-ID.log`) holds the connection and checkpoint-pulls files + chats every 5 min and 2 min before the deadline/idle stop (an unattended
  stop loses at most ~5 min). While moved, only the owner can use the workspace (sharing it: planned).
  `-- COMMAND` runs write no note. RunPod proxy ssh: the mode falls back to terminal and `warning` says sync/note/move
  need RunPod's direct TCP ssh (expose port 22).
JSON: `id`, `provider`, `provider_id`, `gpu`, `price_per_hour`, `state` (`running` | `destroyed`), `ssh` (the full ssh
command while running, else null), `stop` (the command that stops it), `cost_so_far`, `deadline` (unix time),
`idle_stop_minutes`, `end_reason`; with a command also `remote_exit_code` and `output` (last 20000 characters); and
`mode`, `note_path`, `sync` (`state`, `last_push`, `last_pull`, `conflicts`, `error`), `move` (`state`, `url`,
`remote_dir`, `files`), `warning` (why the mode fell back to terminal).
Subcommands: `lpc gpu prices [GPU] [--provider NAME]` (offers, rents nothing; JSON `offers` `[{provider, id, gpu, dph,
where, reliability, vram_gb, disk_gb}]`, `errors`), `lpc gpu ls [--all]` (JSON `rentals` `[{id, provider, provider_id,
gpu, dph, cost_usd, state, started, deadline, idle_stop_minutes, end_reason}]`, `notes`), `lpc gpu ssh ID [--ask-stop]`, `lpc gpu sync ID [--push | --pull]` (one round both ways, or one way; JSON `id`, `sync`),
`lpc gpu stop ID | --all` (returns once the provider no longer lists it; JSON `stopped` `[{...the rental fields}]`,
`failed` (how many could not be stopped), `total_cost`), `lpc connect vast` (reads your Vast key from stdin or a
hidden prompt and stores it in the local vault, never printed). `dph` is US dollars per hour. No provider set up:
exit 9 with the way to add one. Exits: 0, 1, 2, 5, 6, 7, 9, 10, 12, 13, 130.

### Ship

**`lpc connect cloudflare|github [--token-stdin | --token-env VAR]`**: connect an account; kept in the local key store,
never printed. Cloudflare: wrangler sign-in or a token. GitHub: the `gh` login, a code you approve on github.com
(`--device` even when `gh` is signed in), or a token; `--no-gh` skips `gh`; `--allow-delete` also asks for repo delete
rights (only when the person wants the agent to delete repos). `lpc connect ls` lists connections (JSON `connections`
`[{name, connected, how, since, hint, account | login, scopes, env, problem}]`; `hint` is masked). `lpc connect rm NAME
[--logout]` removes one (JSON `removed`, `had`). Connect JSON: `connected`, `how`, `hint`, plus `account` `{id, name}`
(Cloudflare) or `login`, `scopes` (GitHub). Exits: 0, 1, 2, 5, 9, 10, 12, 13.

**`lpc deploy [DIR] [options]`**: deploy to Cloudflare Pages (static folder) or Workers (`wrangler.toml` with `main`).
`--name NAME`, `--domain HOST` (attach a host name on one of your zones), `--branch BRANCH`, `--replace` (repoint an
existing DNS record for `--domain`), `--no-verify` (skip the HTTP 200 wait), `--wait SECONDS` (default 90).
Deploy asks nothing. Deploy on credits without your own Cloudflare: **planned**.
JSON: `kind` (`pages` | `worker`), `project` or `worker`, `branch`, `url`, `deployment_url`, `files`, `cname_target`,
`verified`, `status` (HTTP status of the live check), `verify_secs`; with `--domain` also `domain`, `zone`,
`domain_url`, `domain_verified`, `domain_status`. Not connected: exit 9 (`lpc connect cloudflare`).
Exits: 0, 1, 2, 6, 7, 8 (the DNS record belongs to something else; `--replace`), 9, 11, 12, 13 (a secret found).

**`lpc push [DIR] [--name NAME] [--org ORG] [--private | --public] [-m MESSAGE]`**: push to GitHub with your connection
or `gh` login: `git init`, a `.gitignore` and the first commit when needed; never pushes `.env` or key files, refuses
when a secret is found. A missing repo is made: at a terminal it asks the visibility once; without a TTY (or with
`--yes`) it makes a **private** repo without asking. Pass `--public` only when the person asked. `--pr`: **planned**.
JSON: `repo`, `remote`, `branch`, `commit`, `created`, `fresh_git` (lpc ran `git init`), `url`, `private` (only when
created). Exits: 0, 1, 2, 6, 8, 9, 12, 13 (a secret found).

**`lpc share [DIR] [--role viewer|developer|full] [--name NAME] [--domain HOST]`**: a link to the folder's workspace
for a friend, served from this computer through a Cloudflare tunnel. It uses a link on the LogicPacks domain when
signed in and the API answers, your own host with `--domain` (tunnel and DNS in your Cloudflare account, removed on
stop), else a temporary quick tunnel and says so. `--role` picks which one-time link to print: `viewer` (read only),
`developer` (shell and edits after the owner lets them in) or `full`; default a viewer and a developer link. `--name`
says who the link is for (shown in People). It prints one JSON line when the link is up, then keeps running until
Ctrl-C or `--stop` (then it exits 0). JSON: `url`, `mode` (`named` | `domain` | `quick`), `note` (null unless
temporary), `why` (why there is no LogicPacks link: sign-in, API down; or null), `links` (`{role: one-time link}`),
`folder`. Management, from another call while the share runs: `--people` (JSON `people` `[{id, name, level, state,
waiting}]`), `--approve ID` (JSON `approved`), `--kick ID` (JSON `removed`), `--invite ROLE` (one more one-time link,
JSON `links`), `--stop` (JSON `stopped`: true, or false when nothing was shared). Not shared: exit 6. Invites by handle
or email: **planned**. Exits: 0, 1, 2, 6, 8, 9, 11, 12, 130.

### Notes

**`lpc spaces [ls | new NAME | open [NAME] | search WORDS | claim | serve | stop | import-check DIR]`**: your spaces (notebooks: the same ledgers as
`lp` and the Mac app), local first; shared spaces sync when the API answers. `NAME` is `main` (default), a slug, or
`owner/slug`. Flags: `--offline`, `--refresh` (ls: ask the API now), `--path DIR` (new: adopt a notes folder, never
rewritten), `--sync` (new: keep it on the account too). JSON: ls `spaces` `[{id, owner, slug, title, notes, local,
synced, here, role, group, path}]`, `api` (`online` | `offline` | `skipped`), `handle` (`local` before sign-in),
`signed_in`, `account` (the signed-in handle or null), `sync` (`ready` | `claim_needed` | `mismatch` | `local`); new/open `space`, `path`, `notes`, `url`; search `results`. `search` also takes `--runs` (agent run logs
instead of notes) and `--sync` (sync shared spaces first). `serve` runs the local Spaces API and page the hub's Spaces
tile uses: `--host` (default 127.0.0.1), `--port N` (0 = any free), `--token T` (clients send it as `X-LPC-Token`;
default `LPC_SPACES_TOKEN` or a random one), `--idle-min N` (stop after N idle minutes, 0 = never), `--state FILE`
(writes `{pid, port, token, url}` there, mode 0600). `stop` ends that server. `claim` makes this computer's spaces sign as
the signed-in handle (`--handle H`, `--force` to switch; JSON `handle`, `claimed`, `already`). `import-check DIR` (or
`LPC_NOTES_DIR`) is a read-only dry run of adopting a notes folder: `--name`, `--limit N`, `--no-api`; it writes nothing. Exits: 0, 1, 2, 3, 4, 6, 13.

**`lpc note [ls | read NOTE | new TITLE | edit NOTE | search WORDS | comment NOTE TEXT] [--space S]`**: notes.
`NOTE` is a name, a title, or `space:note` (the `ref` of a search hit, e.g. `local/main:release-checklist`). Body from
`--body TEXT`, `--file PATH` or stdin. `edit`: `--append TEXT`, `--title`, `--category`. `comment`: `--kind
comment|issue|fix|run`. `ls`/`search`: `--limit N`, `--category C`, `--runs` (agent run logs). `search`: `--sync` (sync
shared spaces first). `--offline`: no network. JSON: new/edit/comment `ref`, `space`, `note`, `title`, `category`,
`path`, and `sync` (`ok` | `later`) for a shared space; search `query`, `spaces` (the spaces searched), `ms`, `results`
`[{ref, space, note, title, category, tags, file, path, snippet, score, mtime}]` best first; read `ref`, `space`,
`note`, `title`, `category`, `tags`, `author`, `path`, `mtime`, `frontmatter`, `body` (without the front matter),
`text` (the whole file), `comments`. A note containing a secret value is refused (exit 13). `edit` with no change
flags opens `$EDITOR` only at a terminal. Exits: 0, 1, 2, 6, 13.

### Maintenance

**`lpc doctor`**: binaries, tools, keys (names only), ports, the network (DNS, one HTTPS connect), the LogicPacks API.
JSON: `checks` `[{group, name, ok, detail}]`; an `ok: false` row names what is missing; `network` (`{dns, budget_s,
ms}`). Exits: 0, 1, 2.

**`lpc update [--version V]`**: get the newest native binaries (sha256-checked). JSON: `version`, `files`
`[{name, path}]`. Exits: 0, 1, 2, 6, 12.

**`lpc version`**: JSON `version`, `binaries`. Also `lpc --version`. Exits: 0.

**`lpc agent-help [--llms | --agents-md]`**: this reference, short. `--json`: the schema (`schema`, `commands`,
`global_flags`, `exit_codes`, `error_shape`). `--llms` prints llms.txt; `--agents-md` prints an AGENTS.md snippet.
Exits: 0, 1, 2.

**`lpc tool`**: internal: the workspace agent's Cloudflare/GitHub tool call (JSON request on stdin, JSON answer). Not
for coding agents: use `lpc deploy`, `lpc push` and `lpc connect`. `--list` names the tools that need a confirm.
Exits: 0, 1.

## Recipes

Each `lpc` line shows its exit code and the JSON fields to read: `# exit 0 {url, reused}`.

### 1. Open a folder headless

```sh
lpc code ~/projects/app --no-open --json      # exit 0 {kind, folder, url, port, pid, reused}
lpc code ~/projects/app --no-open --json      # exit 0 {url, reused} a second call reuses the server
lpc ~/projects/app --no-open --json           # exit 0 {kind, url} the hub page instead
lpc stop ~/projects/app --json                # exit 0 {stopped}
```

Give `url` to the person: it is a one-time pair link and signs one browser in. Every call prints a fresh one.

### 2. Generate an image to a path

```sh
lpc gen image --models --json                 # exit 0 {models} what can run here: own keys and, signed in, credits
lpc gen image "a red fox in snow, studio light" -o assets/fox.png --ratio 3:2 --json   # exit 0 {file, bytes, model, own_key}
```

Read `file` and `bytes`; `own_key: true` means your own key paid. Pick `--ratio` from the model's `ratios`. Exit 3: no
own key and no credits (ask the person to add a key or run recipe 7). Exit 7: out of credits. For video add `-s 5`;
with `--no-wait` it returns before the file exists.

### 3. Rent a GPU without prompts, then stop it

```sh
lpc gpu prices RTX4090 --json                 # exit 0 {offers} rents nothing; check dph
lpc gpu RTX4090 --yes --max-price 0.6 --hours 1 --json -- nvidia-smi   # exit 0 {id, state, output, remote_exit_code} then stops
lpc gpu RTX4090 --yes --max-price 0.6 --hours 1 --idle 15 --json        # exit 0 {id, ssh, stop, state} leaves it running
lpc gpu ls --json                             # exit 0 {rentals[].id, rentals[].state, rentals[].cost_usd}
lpc gpu stop <id> --json                      # exit 0 {stopped, total_cost}
lpc gpu ls --json                             # exit 0 {rentals} nothing running any more
lpc gpu RTX4090 --yes --hours 1 --sync --json # exit 0 {id, mode, note_path, sync} copies this folder up (no secrets)
lpc gpu sync <id> --pull --json               # exit 0 {id, sync} brings results back
lpc gpu stop <id> --json                      # exit 0 {stopped, total_cost} brings changes back, then stops
```

Never pass `--yes` to `lpc gpu` unless the person asked to rent; it costs money. With `-- COMMAND` the GPU stops when
the command ends (unless `--keep`). Without a command it keeps running: always stop what you rented; `--hours` and
`--idle` are the safety net. Confirm with `lpc gpu ls --json` that nothing is `running`. Exit 9: no provider key
(`lpc connect vast`, or sign in for credits).

### 4. Deploy

```sh
lpc connect ls --json                         # exit 0 {connections[].connected} cloudflare must be connected
lpc deploy ./site --name my-site --json       # exit 0 {url, verified, status}
```

If Cloudflare is not connected, the person runs `lpc connect cloudflare` (deploy exits 9 until then). Add
`--domain app.example.com` for a host name; `--replace` only when the person agreed to repoint an existing record.

### 5. Push to GitHub

```sh
lpc push . --name my-app -m "first version" --json   # exit 0 {repo, url, created, commit, private}
```

Without a TTY a missing repo is made at once, **private**; add `--public` only when the person asked for a public
repo. Exit 13: a secret was found in the files, nothing was pushed. Exit 9: GitHub is not connected (`lpc connect
github`).

### 6. Share and print the link

```sh
lpc share . --role viewer --json > share.json &   # exit 0 {url, mode, note, links.viewer} keeps running; first line is the JSON
lpc share --people --json                         # exit 0 {people} who joined or waits
lpc share --invite developer --json               # exit 0 {links.developer} one more one-time link
lpc share --stop --json                           # exit 0 {stopped} ends the share above
```

Print `links.viewer` (or `url`). If `mode` is `quick`, tell the person the link is temporary (`note` and `why` say
why). Approve a developer (`--approve ID`) only when the owner says so.

### 7. Sign in and check credits

```sh
lpc whoami --json                 # exit 3 {signed_in, credits} not signed in yet
lpc gen image "a fox" --json      # exit 3 no own key and no credits
lpc login --start --json          # exit 0 {verify_url, user_code, next}
lpc login --finish --json         # exit 0 {handle, credits} after the person clicked Allow
lpc whoami --json                 # exit 0 {signed_in, handle, credits.ai_usd, api}
lpc whoami --json                 # exit 0 {api, note} the API stopped answering: last known account
lpc gen image "a fox" --json      # exit 4 credits are off while the API is down; own keys still work
lpc whoami --cached --json        # exit 0 {handle, credits} no network
```

Show `verify_url` and `user_code` to the person; never approve the sign-in yourself. `lpc login` exits 4 when the API
is not answering: own keys keep working, so carry on with them.

### 8. Search spaces and notes

```sh
lpc note new "Release checklist" --body "Run the tests, then the deploy steps." --space main --json   # exit 0 {ref, path}
lpc note search "deploy steps" --json             # exit 0 {results[].ref, results[].snippet, results[].path}
lpc note read "<ref>" --json                      # exit 0 {body, comments}
lpc spaces ls --json                              # exit 0 {spaces[].id, api}
```

`<ref>` is a `ref` from the search results. Set `LP_AGENT=<your name>` so your notes are signed. Never write secret
values into notes.

### 9. Send an email safely

```sh
lpc mail accounts --json                                                   # exit 0 {accounts[].email}
lpc mail send --to a@example.com --subject "Report" --text-file report.txt --json             # exit 5 no terminal: dry run first
lpc mail send --to a@example.com --subject "Report" --text-file report.txt --dry-run --json   # exit 0 {preview.recipients, sent}
lpc mail send --to a@example.com --subject "Report" --text-file report.txt --yes --json       # exit 0 {sent, result.recipients}
```

Send only when the person asked for that message. Show them the `--dry-run` preview first; the `--yes` send must repeat
the exact same fields within 30 minutes, or it exits 5. `lpc mail draft ...` leaves it for the person to confirm.

### 10. Check the machine first

```sh
lpc doctor --json                 # exit 0 {checks[].ok} anything ok:false names the missing tool or key
lpc version --json                # exit 0 {version, binaries}
```

### 11. Set a folder up

```sh
lpc init . --no-login --json      # exit 0 {folder, account, folder_setup.wrote} own keys only, no sign-in
lpc logout --json                 # exit 0 {was_signed_in, key_switched_off}
```

Use `lpc init . --yes --json` only when the person wants to sign in; without `--yes` or `--no-login` it exits 5 when the API answers (and goes on with `account: offline` when it does not).
