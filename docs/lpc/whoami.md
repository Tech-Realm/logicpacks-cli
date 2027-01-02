# lpc whoami

Who this computer is on LogicPacks: the account handle, the plan, your AI, Studio and GPU credits, the names of the keys
your account lends this computer (never their values), your own key names, and whether the LogicPacks API answers.

## Synopsis

```sh
lpc whoami [--cached] [--json]
```

Signed in, lpc asks the LogicPacks API for fresh numbers first (a few seconds at most) and then prints them. When the API
does not answer, it prints what it knew last with a note, and still exits 0. Not signed in, it prints that (and your own
key names) and exits 3. `--cached` never touches the network.

Signing in is [lpc login](login.md); only the credits part is [lpc credits](credits.md).

## Options

| option | what it does | status |
|---|---|---|
| `--cached` | no network: show what lpc knew last | built |
| `--json` | the account as one JSON object (see JSON output) | built (router) |

## Examples

Run for real, offline (`LPC_API_OFF=1`), in a throwaway `HOME`.

### Mac and Linux

```sh
lpc whoami
lpc whoami --cached
lpc whoami --json | jq .credits
```

Signed in, with the API down:

```text
@lpqa_example (free)
Credits: AI $4.50, Studio $2.00, GPU 30 credits
Keys from your account (through keyd, never shown): REPLICATE_API_TOKEN
Checked 2026-01-02 01:40
LogicPacks API: not answering (https://api.logicpacks.io)
The LogicPacks API is not answering (https://api.logicpacks.io): showing what lpc knew last; own keys keep working.
```

Not signed in (exit 3):

```text
Not signed in to LogicPacks (`lpc login` for credits; own keys work without it).
LogicPacks API: not answering (https://api.logicpacks.io)
```

### Windows (PowerShell)

```powershell
lpc whoami
lpc whoami --json | ConvertFrom-Json | Select-Object handle, plan, credits
```

## JSON output

`lpc whoami --json` prints one line. The fields:

- `signed_in`: `true` or `false`
- `handle`: the account handle, or `null`
- `plan`: the plan name, or `null`
- `credits`: `{"ai_usd", "studio_usd", "gpu_credits", "compute_credits"}`, or `null` when signed out; a field the account
  did not send is missing
- `account_keys`: names of the keys your account lends this computer (through keyd; values are never printed)
- `own_keys`: names of your own keys in this computer's key store
- `api`: `true` (answering), `false` (not answering) or `null` (not checked)
- `api_base`: the LogicPacks API address; `ai_base`: the AI gateway address used for credits
- `checked`: Unix time of the last refresh, or `null`; `source`: which API answer filled it; `key_hint`: a short hint of
  which key this is (never the key)
- `note`: only when lpc could not refresh (API down, or the account refused the key)

Signed in, API down (exit 0):

```json
{"ok":true,"signed_in":true,"handle":"lpqa_example","plan":"free","credits":{"ai_usd":4.5,"studio_usd":2.0,"gpu_credits":30},"account_keys":["REPLICATE_API_TOKEN"],"own_keys":[],"key_hint":null,"api":false,"api_base":"https://api.logicpacks.io","ai_base":"https://api.logicpacks.io/ai/v1","checked":1767300000,"source":"gateway","note":"The LogicPacks API is not answering (https://api.logicpacks.io): showing what lpc knew last; own keys keep working.","command":"whoami","exit_code":0}
```

Not signed in (exit 3): the same fields, with `ok: false` and the error object:

```json
{"ok":false,"signed_in":false,"handle":null,"plan":null,"credits":null,"account_keys":[],"own_keys":[],"key_hint":null,"api":false,"api_base":"https://api.logicpacks.io","ai_base":"https://api.logicpacks.io/ai/v1","checked":null,"source":null,"error":{"code":"not_signed_in","message":"not signed in to LogicPacks","hint":"lpc login"},"command":"whoami","exit_code":3}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | `ok`: signed in (also when the API is down: the last known state, with a note) |
| 1 | `error`: something else went wrong |
| 2 | `usage`: unknown option |
| 3 | `not_signed_in`: not signed in to LogicPacks (the summary is still printed) |

## Offline

`lpc whoami` works offline. Signed in, it shows what lpc knew last and says the API is not answering; it exits 0, so a
script can still read the handle. `--cached` skips the check entirely. Own keys and local models keep working either way.

## Related

- [lpc login](login.md): sign in, and what lpc pulls from your account
- [lpc credits](credits.md): only the credits, with exit 4 when they cannot be checked
- [lpc logout](logout.md): forget the sign-in on this computer
- [Exit codes](exit-codes.md): the one table for all of lpc
