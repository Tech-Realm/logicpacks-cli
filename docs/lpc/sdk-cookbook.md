# LogicPacks SDK cookbook

Short recipes for the Python SDK (`import logicpacks as lpc`), the same package that gives you the `lpc` command.
Each recipe is a script in [`recipes/`](recipes/) that you can run as it is:

```sh
pip install -U logicpacks
python docs/lpc/recipes/03_image.py            # mock mode: no network, no keys, nothing charged
python docs/lpc/recipes/03_image.py --real     # your real keys / account (paid steps still only show the price)
python docs/lpc/recipes/03_image.py --real --yes
```

How every recipe behaves:

- **Mock mode by default.** Without `--real` a recipe sets `LOGICPACKS_MOCK=1` before it imports `logicpacks`: every call
  answers from a stand-in on this computer, nothing leaves the computer, nothing is charged, and every answer says "mock".
  You can do the same in your own code with `lpc.mock(True)` or `LOGICPACKS_MOCK=1`.
- **Paid steps need `--yes`.** With `--real` the picture, video, GPU and deploy recipes show the price, the payer and the
  caps, and stop there. Add `--yes` to actually make, rent or deploy.
- **Plain errors.** A LogicPacks error is one sentence (`lpc.Error`); the recipes print it as `LogicPacks: ...` and exit 1.
- **Exit codes.** 0 done, 1 a LogicPacks error, 77 a piece the recipe needs is not in your version of `logicpacks` yet
  (the recipe prints `SKIP:` and the reason; `pip install -U logicpacks`).
- **Outputs** go to `./lpc-cookbook-out/` in the folder you run from.

Who pays, in one line: **your own keys and logins first** (OpenAI / Replicate / Vast keys in this computer's vault, your
wrangler and gh sign-ins), **LogicPacks credits** when you have no key for it, you are signed in, and the LogicPacks API
answers. When the API does not answer, everything that runs on your own keys keeps working and the SDK says plainly that
credits are off.

| # | Recipe | The same as |
|---|---|---|
| 1 | [Sign in and see your credits](#1-sign-in-and-see-your-credits) | `lpc login`, `lpc whoami` |
| 2 | [Open a folder workspace and get its URL](#2-open-a-folder-workspace-and-get-its-url) | `lpc code .` |
| 3 | [Generate a picture (own key or credits)](#3-generate-a-picture-own-key-or-credits) | `lpc gen image` |
| 4 | [Generate a video and wait for it](#4-generate-a-video-and-wait-for-it) | `lpc gen video` |
| 5 | [Rent a GPU, run a command, stop it](#5-rent-a-gpu-run-a-command-stop-it) | `lpc gpu RTX4090` |
| 6 | [Deploy a folder](#6-deploy-a-folder) | `lpc deploy` |
| 7 | [Push a folder to GitHub](#7-push-a-folder-to-github) | `lpc push` |
| 8 | [List spaces, add a note, find it](#8-list-spaces-add-a-note-find-it) | `lpc spaces ls`, `lpc note new` |
| 9 | [Drive `lpc --json` from Python](#9-drive-lpc---json-from-python) | any `lpc ... --json` |

## 1. Sign in and see your credits

[`recipes/01_login_and_credits.py`](recipes/01_login_and_credits.py)

Signing in works like Claude Code's: `lpc login` in a terminal (or `lpc.login()` in Python) opens the browser to your
LogicPacks account, with a link and a short code as the fallback. It never reads typed input. After that your credits
(AI, Studio, GPU) and the keys in your LogicPacks vault light up for every `lpc` command and SDK call. Vault keys are used
through placeholders: no key is ever printed or written into your code.

```python
import logicpacks as lpc

lpc.login()          # api_key=..., LOGICPACKS_API_KEY, the key `lpc login` saved here, else the browser link + code
lpc.whoami()         # who you are signed in as (no secret in it)
lpc.credits()        # AI dollars, GPU credits, compute credits; a part that cannot be read says why
lpc.status()         # newer SDKs: is the LogicPacks API answering, are credits on right now
```

For scripts and CI, set `LOGICPACKS_API_KEY` in the environment (from your secret store) instead of the browser sign-in.
Signing in is optional: recipes 2 to 9 all work with your own keys and logins and no LogicPacks account.

## 2. Open a folder workspace and get its URL

[`recipes/02_open_workspace.py`](recipes/02_open_workspace.py)

```python
ws = lpc.open(".")                          # the coding workspace for this folder, on 127.0.0.1
ws.url                                      # open it in a browser; the pairing token in it works once
lpc.open(".").reused                        # True: one server per folder and kind, a second open reuses it
studio = lpc.open(".", kind="creative")     # Creative Studio; kind="hub" is the page with every tile
ws.open_browser()
ws.stop(); studio.stop()                    # servers keep running after Python ends until you stop them
```

Nothing is hosted and nothing is charged: the workspace runs on your computer and stops when you stop it (or the computer).

## 3. Generate a picture (own key or credits)

[`recipes/03_image.py`](recipes/03_image.py)

```python
lpc.gen.how()                                             # who would pay for a picture and a video right now
lpc.gen.image("a lighthouse at dawn", dry_run=True)       # the price and the payer; makes nothing
img = lpc.gen.image("a lighthouse at dawn", out="lighthouse.png")
img.paid_by                                               # "your openai key" or "LogicPacks credits"

lpc.keys.add_own("openai", kind="media")                  # your own key: hidden prompt, kept in this computer's vault
lpc.gen.image("logo, flat", pay="own", out="logo.png")    # pay="own" never falls back to credits
```

Own keys for pictures: OpenAI or Replicate. In a script, pass the key from your secret store with
`add_own("openai", kind="media", value=os.environ["OPENAI_API_KEY"])`; never type a key into a notebook cell.
Older SDKs without `lpc.gen` use `lpc.image(prompt)` (the LogicPacks gateway); the recipe handles both.

## 4. Generate a video and wait for it

[`recipes/04_video.py`](recipes/04_video.py)

```python
lpc.gen.video("slow waves at dusk", seconds=4, dry_run=True)        # the price and the payer
vid = lpc.gen.video("slow waves at dusk", seconds=4, out="waves.mp4")   # a progress bar; returns when done
vid.paid_by
lpc.video_result(vid.id)                                             # pick a render up again later by its id
```

Own key for video: Replicate. Without one, credits pay when you are signed in and the API answers.

## 5. Rent a GPU, run a command, stop it

[`recipes/05_gpu.py`](recipes/05_gpu.py)

```python
lpc.gpu.rent("RTX4090", minutes=10, max_usd=1, dry_run=True)    # which account would pay, the caps; rents nothing

with lpc.gpu.rent("RTX4090", minutes=10, max_usd=1) as s:      # leaving the block stops it, even on an error
    s.run("nvidia-smi")                                         # output shows live; returns the exit code
    s.cost                                                      # dollars on your account, credits on LogicPacks credits
    s.ssh_argv()                                                # connect from your own terminal
```

Your own Vast account pays first (a Vast key in the vault, and `logicpacks machine config allow_rent true` once); else
LogicPacks credits. Every rent has a cap (`max_usd`) and stops by itself after `minutes`. Files that are only on the GPU
are gone after `stop()`: copy them off first. Older SDKs use `lpc.gpu.launch(..., max_credits=N, confirm=True)`,
`lpc.gpu.exec(...)`, `lpc.gpu.stop()`; the recipe handles both.

## 6. Deploy a folder

[`recipes/06_deploy.py`](recipes/06_deploy.py)

```python
lpc.deploy("site/", dry_run=True)                 # what would go up and what it costs; uploads nothing
d = lpc.deploy("site/", target="cloudflare")      # your own Cloudflare Pages, your wrangler sign-in
d.url
```

`target="cloudflare"` uses your Cloudflare account (`lpc connect cloudflare` once); nothing goes through LogicPacks.
`target=None` picks LogicPacks Deploy when the API answers and you are signed in, else your Cloudflare.

## 7. Push a folder to GitHub

[`recipes/07_push.py`](recipes/07_push.py)

```python
r = lpc.push(".", repo="me/site", private=True, message="first version")
r.url, r.created                                  # the repo, and whether it was made just now
```

Push runs your own git and gh (`lpc connect github` or `gh auth login` once); nothing goes to LogicPacks. A folder that is
not a repo yet becomes one on branch `main`; a missing repo is made, private unless `private=False`. A file that looks
like a secret (`.env`, a private key) stops the push unless it is in `.gitignore`.

## 8. List spaces, add a note, find it

[`recipes/08_spaces_and_notes.py`](recipes/08_spaces_and_notes.py)

Spaces are your notebooks: the same ledgers as `lp ledger` and the LogicPacks Mac app. They are local first (no sign-in
and no API needed); shared spaces sync when the LogicPacks API answers, and an answer from the local copy says
`offline: true`.

```python
lpc.spaces.search("pdf")                          # public spaces and packs

from lp.lpc import spaces as S                    # the module behind `lpc spaces` / `lpc note` (the --json shapes)
S.list_spaces()["spaces"]
n = S.new_note("Deploy steps", body="1. lpc deploy --json", category="Projects", tags="howto")
S.search("deploy steps")["results"]               # ranked hits: ref, title, space, path, snippet
S.add_comment(n["ref"], "checked")
S.read_note(n["ref"])
```

A note with a secret-looking value is refused: keep the value in the vault and write `{{key:NAME}}` in the note. In mock
mode the recipe writes to a throwaway folder (set `LP_HOME` to choose one); with `--real` it uses your spaces.

## 9. Drive `lpc --json` from Python

[`recipes/09_cli_json_subprocess.py`](recipes/09_cli_json_subprocess.py)

Every `lpc` command takes `--json`: one JSON object on stdout, human text on stderr, and a documented exit code. That makes
`lpc` easy to drive from any language or coding agent (`lpc agent-help` lists every command for agents).

```python
import json, subprocess

def lpc(*args):
    p = subprocess.run(["lpc", *args, "--json"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return p.returncode, json.loads(p.stdout or "null")

rc, data = lpc("note", "search", "deploy steps")
if rc == 0:
    print(data["results"][0]["ref"])
elif rc == 4:
    print("the LogicPacks API is not answering; local results only")
```

| exit | meaning |
|---|---|
| 0 | ok |
| 1 | error |
| 2 | usage (a wrong flag or command) |
| 3 | not signed in (`lpc login`) |
| 4 | the LogicPacks API is not answering |
| 6 | not found |
| 13 | refused (a secret-looking value, or no access) |
| 130 | interrupted |

Errors in `--json` look like `{"ok": false, "error": {"code": ..., "message": ..., "hint": ...}, "exit_code": N}`.

On macOS, `/usr/sbin/lpc` is an unrelated system tool (printer control). If `lpc --version` does not print `lpc <version>`,
put pip's script folder first on your `PATH`, or run `python -m lp.lpc.main` (what the recipe does when it can; set
`LPC_CMD` to choose).

## Tests

`tests/test_docs_sdk_recipes.py` runs every recipe in its own Python process, in mock mode, in a fresh folder, with no
LogicPacks key and the network blocked, and checks exit 0 and its output. A recipe that exits 77 is a skip with its own
reason, but only on a tree that really lacks the piece: when the code under test has it (the SDK's `open`/`push`,
`lp.lpc.spaces`, `spaces`/`note` in the router, as in lpc 1.1.0), a skip fails the test, and recipe 9 must run its
`spaces`/`note` steps instead of saying the command is missing. On logicpacks 1.1.0 every piece is in the package itself, so no
recipe skips there. A stand-in for an older `logicpacks` checks the other side: there recipes 2, 7, 8 and 9 exit 77 with a
reason that says what to install. It also checks that `--real` without `--yes` makes nothing. To check the recipes against another tree (a merge):
`LPC_RECIPES_CODE_ROOT=/path/to/tree python -m unittest tests.test_docs_sdk_recipes`.
