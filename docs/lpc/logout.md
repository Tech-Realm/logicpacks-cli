# lpc logout

Forget this computer's LogicPacks sign-in. When the account answers, lpc also switches this computer's key off on the
account; when it does not, the key still leaves this computer at once and lpc tells you where to switch it off.

## Synopsis

```sh
lpc logout [--json]
```

Nothing is asked and nothing else is removed: your own keys, spaces, notes and folders stay. Running it when there is no
sign-in is fine (exit 0). Sign in again with [lpc login](login.md).

## Options

| option | what it does | status |
|---|---|---|
| `--json` | one JSON object on stdout (see JSON output) | built (router) |
| `--all-computers` | switch off every key the account made for your computers, not only this one | planned |

## Examples

Run for real, offline (`LPC_API_OFF=1`), in a throwaway `HOME`.

### Mac and Linux

```sh
lpc logout
lpc logout --json
```

```text
This computer had no LogicPacks sign-in.
```

Signed in, the account answering: `Signed out of @you here, and this computer's key is switched off on your account.`
The account not answering: `Signed out of @you here: the key is gone from this computer. Switch it off everywhere:
https://logicpacks.io/access?tab=keys`.

### Windows (PowerShell)

```powershell
lpc logout
lpc logout --json | ConvertFrom-Json | Select-Object was_signed_in, key_switched_off
```

## JSON output

One line with:

- `was_signed_in`: `true` when this computer had a sign-in in its key store
- `handle`: the account handle lpc knew, or `null`
- `key_switched_off`: `true` when the key was also switched off on the account
- `note`: only when `LOGICPACKS_API_KEY` is still set in the shell (lpc cannot unset it for you)

```json
{"ok":true,"was_signed_in":false,"handle":null,"key_switched_off":false,"command":"logout","exit_code":0}
```

## Exit codes

| code | meaning |
|---|---|
| 0 | `ok`: done, also when there was no sign-in or the account did not answer |
| 1 | `error`: something else went wrong |
| 2 | `usage`: unknown option (also `--all-computers`, still planned) |

## Offline

`lpc logout` always works offline: the key and the cached account leave this computer at once. lpc cannot switch the key
off on the account then, so `key_switched_off` is `false` and the text points to https://logicpacks.io/access?tab=keys.

## Related

- [lpc login](login.md): sign in again
- [lpc whoami](whoami.md): check that the sign-in is gone (exit 3)
- [Exit codes](exit-codes.md): the one table for all of lpc
