# lpc credits

Your LogicPacks credits: AI, Studio and GPU. The credits part of [lpc whoami](whoami.md), with a stricter exit code, so a
script or agent can tell "no numbers right now" from "here are the numbers".

## Synopsis

```sh
lpc credits [--cached] [--json]
```

Signed in, lpc asks the LogicPacks API for fresh numbers and prints them (exit 0). When the API does not answer, it says
so and exits 4, with the last known numbers in the message and in the JSON. `--cached` prints the last known numbers
without the network and exits 0. Not signed in: exit 3 (own keys work without credits).

## Options

| option | what it does | status |
|---|---|---|
| `--cached` | no network: the last known numbers (exit 0 when signed in) | built |
| `--json` | the credits as one JSON object (see JSON output) | built (router) |

## Examples

Run for real, offline (`LPC_API_OFF=1`), in a throwaway `HOME`.

### Mac and Linux

```sh
lpc credits
lpc credits --cached
lpc credits --cached --json | jq .credits.ai_usd
```

Signed in, API down (exit 4):

```text
lpc credits: the LogicPacks API is not answering (https://api.logicpacks.io), so lpc cannot show your credits now. Last known: AI $4.50, Studio $2.00, GPU 30 credits.
  hint: try again in a minute, or lpc credits --cached; own keys keep working
```

`lpc credits --cached` (exit 0):

```text
@lpqa_example (free): AI $4.50, Studio $2.00, GPU 30 credits
```

Not signed in (exit 3):

```text
lpc credits: not signed in to LogicPacks: no credits here (own keys work without them)
  hint: lpc login, or your own key: lpc keys add <provider>
```

### Windows (PowerShell)

```powershell
lpc credits
lpc credits --cached --json | ConvertFrom-Json | Select-Object -ExpandProperty credits
```

## JSON output

On success (exit 0) one line with:

- `handle`: the account handle
- `plan`: the plan name, or `null`
- `credits`: `{"ai_usd", "studio_usd", "gpu_credits", "compute_credits"}` (the same object as `lpc whoami`); a field the
  account did not send is missing
- `checked`: Unix time the numbers were fetched, or `null`
- `api`: `true` (answering), `false` (not answering) or `null` (not checked)

```json
{"ok":true,"handle":"lpqa_example","plan":"free","credits":{"ai_usd":4.5,"studio_usd":2.0,"gpu_credits":30},"checked":1767300000,"api":false,"command":"credits","exit_code":0}
```

The API not answering (exit 4): lpc's error object, with the last known `credits` and `checked` next to it:

```json
{"ok":false,"error":{"code":"api_unavailable","message":"the LogicPacks API is not answering (https://api.logicpacks.io), so lpc cannot show your credits now. Last known: AI $4.50, Studio $2.00, GPU 30 credits.","hint":"try again in a minute, or lpc credits --cached; own keys keep working"},"exit_code":4,"command":"credits","credits":{"ai_usd":4.5,"studio_usd":2.0,"gpu_credits":30},"checked":1767300000}
```

Not signed in (exit 3):

```json
{"ok":false,"error":{"code":"not_signed_in","message":"not signed in to LogicPacks: no credits here (own keys work without them)","hint":"lpc login, or your own key: lpc keys add <provider>"},"exit_code":3,"command":"credits"}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | `ok`: the numbers (fresh, or the last known ones with `--cached`) |
| 1 | `error`: something else went wrong |
| 2 | `usage`: unknown option |
| 3 | `not_signed_in`: not signed in, or the account refused this computer's key (`lpc login --force`) |
| 4 | `api_unavailable`: the LogicPacks API or the account did not answer; the last known numbers ride along |

## Offline

Offline, `lpc credits` exits 4 and shows the last known numbers; `lpc credits --cached` exits 0 with them. Nothing else
stops: features fall back to your own keys and local models, and credits light up again by themselves when the API
answers.

## Related

- [lpc whoami](whoami.md): the whole account summary (exit 0 with the last known state when the API is down)
- [lpc login](login.md): sign in to get credits
- [lpc gen](gen.md): image and video on credits or your own keys
- [Exit codes](exit-codes.md): the one table for all of lpc
