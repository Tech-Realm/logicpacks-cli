# lpc gen

Make an image or a short video from a prompt, right in the terminal. The result is saved as a file in your folder.

## Synopsis

```sh
lpc gen image PROMPT [-m MODEL] [-o FILE] [--ratio R] [--size S] [--ref FILE ...] [--own | --credits] [--json]
lpc gen video PROMPT [-m MODEL] [-o FILE] [--ratio R] [--size S] [-s SECONDS] [--start FILE] [--ref FILE ...] [--no-wait] [--own | --credits] [--json]
lpc gen image --models [--own | --credits] [--json]
lpc gen video --models [--own | --credits] [--json]
```

`--json`, `--yes`, `--no-input` and `--no-open` are lpc's global flags: they work on every command, in any position.
Agents can set them once as environment variables instead: `LPC_JSON=1`, `LPC_YES=1`, `LPC_NO_INPUT=1`,
`LPC_NO_BROWSER=1`. `--json` also means no prompts.

## Sign in first (optional): lpc login

```sh
lpc login
```

You sign in from the terminal with your browser, like other developer tools: `lpc login` prints a one-time code and opens logicpacks.io in your
browser, you sign in there and click Allow, and the terminal finishes by itself with your handle and credits. On ssh or a
computer with no browser, `lpc login --no-open` prints the link and the code, and you approve it on any device. Agents
use `lpc login --start --json` (prints the link and code, returns) and then `lpc login --finish --json` (waits for the
approval). `lpc whoami` shows who is signed in, the credits left and whether the LogicPacks API answers.

Signing in pulls your account's credits, and the vault keys stored on your account as lp placeholders, to this computer.
The values are never printed and never written to a project file. After that `lpc gen` can run on LogicPacks credits
with no provider key of your own. See [lpc login](login.md) for the details.

## Who pays: your own keys or LogicPacks credits

`lpc gen` works with no LogicPacks account at all. It has two ways to pay for a picture or a video:

| way | when it is used | what you need |
|---|---|---|
| Your own provider key | you have a key for a provider below | the key in your environment or in this computer's vault |
| LogicPacks credits | you have no own key for it, are signed in, and the LogicPacks API answers | `lpc login` |

How the choice is made:

1. With `-m MODEL`, the model decides. Ids that start with `own:` run on your own key; any other id runs on LogicPacks
   credits.
2. Without `-m`, your own key comes first: when you have a key that makes pictures (or videos), its first model is used
   and no credits are spent. (One exception: a Google key kept only as `GOOGLE_API_KEY` is used after credits; name it
   `GEMINI_API_KEY` to put it first.)
3. With no own key, LogicPacks credits are used when you are signed in, have credits left and the LogicPacks API
   answers. The first model that is available on credits is used.
4. With neither, `lpc gen` stops with `not_signed_in` (exit 3) and says what to do: `lpc login`, or add a key.
5. `--own` uses only your own keys. `--credits` uses only LogicPacks credits: signed out it stops with exit 3 (`lpc login`), signed in
   it stops plainly (exit 1) when they are not available right now.

Credits light up by themselves: there is nothing to switch on. As soon as you are signed in and the LogicPacks API
answers, `lpc gen image --models` lists the credit models next to your own ones.

### Own keys

| provider | key names (first one found wins) | image | video |
|---|---|---|---|
| OpenAI | `OPENAI_API_KEY` | yes | yes |
| Google | `GEMINI_API_KEY`, `GOOGLE_API_KEY` | yes | yes |
| Replicate | `REPLICATE_API_TOKEN` | yes | yes |
| fal | `FAL_KEY` | yes | yes |

`lpc gen` looks in the environment first, then in this computer's vault. To keep a key in the vault instead of your shell:

```sh
lpc keys add openai          # asks for the key (hidden); agents: ... | lpc keys add openai --stdin
```

The key is read without echo and stays on this computer. Calls with your own key go straight from your computer to
the provider: never through LogicPacks, and no LogicPacks credits are used. Error text from a provider is shown with any
piece of the key taken out.

## Provider and model selection

List what you can use on this computer right now:

```sh
lpc gen image --models
lpc gen video --models --json
```

Each line shows the model id, its name and who pays (your own key, or the credits it costs per size). Pick one with `-m`:

```sh
lpc gen image "a logo, flat colours" -m own:openai/gpt-image-1-mini
lpc gen video "waves at dusk" -m own:google/veo-3.1-fast-generate-preview
```

Own model ids look like `own:<provider>/<model>`, for example `own:openai/gpt-image-2`, `own:replicate/black-forest-labs/flux-schnell`
or `own:fal/fal-ai/nano-banana`. Only models for providers you have a key for are listed. The credit models depend on
your account and are listed by the LogicPacks API when it answers.

## Options

| option | what it does | status |
|---|---|---|
| `PROMPT` | what the picture or video shows (words after the kind; quote it) | built |
| `-m`, `--model MODEL` | a model id from `--models`; `own:...` runs on your own key | built |
| `-o`, `--output FILE` | the file to write (default: see [Output files](#output-files)) | built |
| `--ratio R` | shape, for example `1:1`, `16:9`, `9:16` | built |
| `--size S` | quality on credits, for example `1K`, `2K`, `480p` (each model lists its own) | built |
| `--ref FILE` | a reference picture; repeat for more (own-key models that take them) | built |
| `-s`, `--seconds N` | video length (default: the model's shortest) | built (video) |
| `--start FILE` | a start frame for a video (models that take one) | built (video) |
| `--no-wait` | start the video and return; the job keeps running at the provider | built (video) |
| `--own` | use only your own keys | built |
| `--credits` | use only LogicPacks credits | built |
| `--models` | list the models you can use here, then exit | built |
| `--json` | print exactly one JSON object on stdout; human text goes to stderr (also `LPC_JSON=1`) | built |
| `--no-input` | never ask anything; a missing answer fails instead (global lpc flag; also `LPC_NO_INPUT=1`) | built |

References and start frames go with own-key models. On credits, use Creative Studio (`lpc creative .`) for those.

## Output files

Without `-o`, files go into the folder you run `lpc gen` in, next to what Creative Studio makes:

```text
creative/images/<date>-<time>-<words-from-the-prompt>.png
creative/videos/<date>-<time>-<words-from-the-prompt>.mp4
```

For example `creative/images/20261231-184500-a-red-fox-in-snow.png`. The folders are made when needed. If the name is
taken, `-2`, `-3` and so on are added. When the provider sends a different picture format (JPEG or WebP), the file gets
the right extension. With `-o FILE` the file is written exactly there.

A video takes minutes. While it runs, a progress line shows on a terminal. With `--no-wait` nothing is saved: you get
the job back and the video stays in your provider account (own key) or in Creative Studio (credits).

## JSON output

With `--json`, stdout is one JSON object. After a picture or a finished video:

| field | meaning |
|---|---|
| `file` | full path of the saved file |
| `bytes` | its size |
| `model` | the model id used |
| `label` | the model's name |
| `provider` | the provider, for own keys (`openai`, `google`, `replicate`, `fal`) |
| `own_key` | `true` when your own key paid, `false` on LogicPacks credits |
| `credits` | credits spent (`0` on your own key) |
| `estimated` | `true` when `credits` is an estimate |
| `status` | for videos: `completed`, or `still making` when it ran past the wait |

`--models --json` prints `{"models": [...]}`, one entry per model with `id`, `kind`, `label`, `own`, `provider`,
`available`, `credits`, `resolutions`, `seconds` and `ratios`.

Every `--json` answer also carries `"ok": true`, `"command": "gen"` and `"exit_code": 0`.

`--models --json` prints `{"ok": true, "models": [...], ...}`, one entry per model with `id`, `kind`, `label`, `own`,
`provider`, `available`, `credits`, `resolutions`, `seconds` and `ratios`. With no own key and no credits the list is
empty (`"models": []`) and the exit code is still 0.

On failure, with `--json`, stdout holds one error object and the exit code is not 0. For example, with no own key and no
sign-in:

```json
{"ok": false, "error": {"code": "not_signed_in", "message": "Not signed in to LogicPacks: run `lpc login` for credits, or use your own key ...", "hint": "lpc login, or lpc keys add openai"}, "exit_code": 3, "command": "gen"}
```

`error.code` is the name from the table below and `exit_code` its number. `hint`, when there is one, is the next thing to
run. Text for people goes to stderr, so stdout stays one JSON object even when an option is wrong.

## Exit codes

lpc commands share one table. The ones `lpc gen` returns:

| code | name | when |
|---|---|---|
| 0 | `ok` | the file was saved, the video was started (`--no-wait`), or the list was printed (also an empty list) |
| 1 | `error` | anything not listed here, for example: `--credits` while signed in but credits are not available (the LogicPacks API does not answer); `--own` with no own key; an `own:` model id that does not exist; an empty prompt; references with a credit model; the provider failed |
| 2 | `usage` | no kind (`image` or `video`), or an unknown option |
| 3 | `not_signed_in` | no `-m`, `--own` or `--credits`, no own key, and no credits to use (not signed in, or none left); or `--credits` / `-m` with a credit model while you are not signed in |
| 4 | `api_unavailable` | signed in, no own key for this, and the LogicPacks API is not answering: credits are off for now (an own key or a local model still works; the hint names `lpc keys add`) |
| 6 | `not_found` | the provider does not know that model or job (it may have been renamed) |
| 7 | `limit` | your provider account is out of credit, or the provider rate-limited you |
| 9 | `missing_dependency` | reserved for a missing tool or key; this build reports a missing key as 3 or 13 instead |
| 12 | `network` | the provider could not be reached |
| 13 | `forbidden` | the provider refused your key, or `-m own:...` names a provider you have no key for |
| 130 | `interrupted` | stopped with Ctrl-C |

Scripts should read `error.code` (with `--json`) rather than the message text, which can change.

## Offline

- No LogicPacks account, or the LogicPacks API does not answer: own keys work exactly the same. Nothing else changes.
- `--credits` signed in while the API does not answer: it stops (exit 1) and says that credits are not available right now.
  Signed out, it is exit 3 (`not_signed_in`), like every other signed-out case.
  Nothing is charged.
- No own key and no credits: it stops (exit 3) and says what to do: sign in with `lpc login`, or add a key
  (`lpc keys add <provider>`).
- No internet at all: provider calls fail with `network` (exit 12). Nothing is charged.
- A failed call saves no file. When it was a credit model with the default output name, the empty `creative/images/` or
  `creative/videos/` folder it made for the file can be left behind; it is safe to delete.

## Examples

### Mac and Linux

```sh
lpc gen image "a red fox in snow"
lpc gen image "logo, flat" -m own:openai/gpt-image-1-mini --ratio 1:1 -o logo.png
lpc gen image "same style, a blue bird" --ref style.png -m own:google/gemini-2.5-flash-image
lpc gen video "waves at dusk" --seconds 5 -o waves.mp4
lpc gen video "she waves" --start frame.png
lpc gen image "a red fox" --own --json | jq -r .file
OPENAI_API_KEY=... lpc gen image "a cat on a sofa"
```

### Windows (PowerShell)

```powershell
lpc gen image "a red fox in snow"
lpc gen image "logo, flat" -m own:openai/gpt-image-1-mini --ratio 1:1 -o logo.png
lpc gen video "waves at dusk" --seconds 5 -o waves.mp4
(lpc gen image "a red fox" --own --json | ConvertFrom-Json).file
$env:OPENAI_API_KEY = "..."; lpc gen image "a cat on a sofa"
```

### Windows (cmd)

```bat
lpc gen image "a red fox in snow" -o fox.png
set OPENAI_API_KEY=...
lpc gen image "a cat on a sofa" --json
```

### For agents

```sh
lpc gen image "a red fox" -o fox.png --json          # one JSON object on stdout; check the exit code
lpc gen image --models --json                         # what this computer can use right now
```

## Related

- [lpc login](login.md): sign in to your LogicPacks account for credits
- [lpc creative](creative.md): Creative Studio in the browser, with the same models
- [lpc gpu](gpu.md): rent a GPU for your own models
