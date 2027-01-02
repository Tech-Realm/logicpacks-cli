# lpc approve

Allow (or deny) what an AI agent asked for. The agent stopped with exit 5 and a code like `K7QM-4XPD`; you run:

```sh
lpc approve K7QM-4XPD
```

It shows what the agent wants (for an email attachment: file name, full path, size, type, recipients, which agent) and
asks, on your terminal:

- `y`: allow once. The agent reruns the same command and it goes through one time.
- `all`, then typing `allow all`: allow everything of this kind for that agent until its session ends (dangerous; still
  logged; end it with `lpc approvals end SESSION`).
- anything else: deny. Nothing is done; the same action answers exit 13 for 5 minutes.

## Who can approve

Only a person at a terminal. Refused (exit 13) with `--json`, `--yes` or `--no-input`, without a terminal, under an AI
agent, and from the asking agent's own process tree (an agent cannot approve its own request, not even through a
pseudo terminal). Codes are single use and expire after 10 minutes. You can also approve on the Mail page.
Terminals that LogicPacks opens for you (the hub's Terminal, `lpc code`) count as agent terminals in 1.1.3, because
an agent may run in them: approve on the Mail page, or in a terminal window of your own.

Keys and sign-in files are never offered for approval: they are refused before a code exists. See
[approvals.md](approvals.md), including the plain limit of what approvals can stop.

## Synopsis

```sh
lpc approve CODE
```

## Options

| option | what it does | status |
|---|---|---|
| `--json` | refused: approving needs a person | built (router) |

## JSON output

The answer (`code`, `decision`: `once`, `session` or `deny`) is printed as text; with `--json` approving is refused.

## Exit codes

| code | name | when |
|---|---|---|
| 0 | ok | approved or denied |
| 2 | usage | no code, or more than one argument |
| 6 | not_found | no such code waiting (wrong, used or expired) |
| 13 | forbidden | not a person at a terminal, under an AI agent, or from the asking agent's own terminal |

## Related

- [approvals.md](approvals.md): tokens, pending codes, the audit log
- [mail.md](mail.md): lpc mail
