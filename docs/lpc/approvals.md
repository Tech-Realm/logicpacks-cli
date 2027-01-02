# lpc approvals

A person says yes before an AI agent does something that leaves your computer. First (1.1.3): **attaching a file to an
email**. Later, the same system covers deploys, pushes, deletes and GPU rentals over a price.

## What happens

When any AI agent attaches a file (the Mail page agent, the hub agent, a coding agent running `lpc mail draft` or
`lpc mail send`), it stops first:

- **On the Mail page** a card shows the file name, the full path, the size and type, the recipients and which agent
  asked, with three buttons: **Allow once**, **Deny**, and **Allow all for this session** (red: from then on that agent
  attaches files without asking until its session ends; every attach is still logged).
- **Without a page** (a terminal, a script, a coding agent) the command exits **5** (`needs_confirm`) with a short
  code:

```json
{"ok": false, "command": "mail", "exit_code": 5,
 "error": {"code": "needs_confirm", "message": "a person must allow attaching 1 file", "hint": "lpc approve K7QM-4XPD"},
 "needs_confirm": {"scope": "mail.attach", "files": [{"name": "report.pdf", "path": "/home/agent/work/report.pdf",
   "size": 182044, "type": "application/pdf"}], "recipients": ["ana@example.com"], "agent": "claude-code"},
 "code": "K7QM-4XPD", "expires": 1767370920}
```

You run `lpc approve K7QM-4XPD` in your own terminal (or click on the Mail page); the agent reruns the same command and
it goes through once. See [approve.md](approve.md).

A code is single use, works for 10 minutes, and is bound to that exact action: the files (their real paths, content and
size), the recipients and the account. A changed byte or an extra recipient needs a new code. A denied action answers
exit 13 for 5 minutes instead of asking again.

## Never, with any approval

Keys and sign-ins are refused before any card is shown, with "allow all" and with a token too: `~/.ssh`, `~/.aws`,
`~/.gnupg`, the LogicPacks vault and home, `.env` files, `*.pem`/`*.key` files, browser profiles, keychains, files that
hold a private key or a live-looking token, and links to them. Exit 13 (`forbidden`), no code. The one way past it is
still `--with-secrets FILE`, typed by you at a terminal, for that one file (see [mail.md](mail.md)).

## Standing tokens (unattended runs)

```sh
lpc approvals token --scope mail.attach --folder ~/reports --expires 2h
```

Only a person at a terminal can make one (never with `--json`, `--yes`, `--no-input`, or under an AI agent). It is
printed once; give it to the agent as `LPC_APPROVAL_TOKEN` (or `--approval-token`). It allows `mail.attach` for files
under that folder (symlinks resolved) until it expires (30m, 2h, 1d; at most 7 days). Outside the folder, after it
expires or after a revoke, the agent gets a code again. The token file keeps only a hash of it.

```sh
lpc approvals ls                 # tokens (never shown in full) and allow-all sessions
lpc approvals revoke 3f9c2a      # or: lpc approvals revoke all
lpc approvals pending            # codes waiting for you
lpc approvals log                # every request, approval, denial and use
```

## Synopsis

```sh
lpc approve CODE
lpc approvals pending|ls [--json]
lpc approvals token --scope mail.attach --folder DIR [--expires DUR]
lpc approvals revoke ID|all
lpc approvals end SESSION
lpc approvals log [--limit N]
```

## Where it is kept

`~/.logicpacks/approvals/` (or `$LP_HOME/approvals`): owner-only files (pending codes, approved actions, allow-all
sessions, token hashes). The audit log is `~/.logicpacks/logs/agent-audit.jsonl`: what was asked, by which agent, who
decided, and every use of a token or an allow-all. It never holds file content or a token.

## The limit, in plain words

Approvals stop an agent that works through lpc, the Mail page and their tools. They are not a sandbox. A program that
runs as you on your own computer (an agent with a shell can start one) can read and change the same files you can,
including these. lpc makes that hard and visible (the agent's own terminal cannot approve, records are signed and a
changed one is ignored and logged), and the key and sign-in blocks above are checked again by the mail program on the
bytes it reads. If you let an agent run any command it likes, treat it as you.

## Exit codes

| code | name | when |
|---|---|---|
| 0 | ok | approved, denied, listed, revoked |
| 2 | usage | a wrong command or option |
| 5 | needs_confirm | (the agent's command) a person must allow it: the answer carries `code` |
| 6 | not_found | no such code waiting (wrong, used or expired), no such token |
| 13 | forbidden | not a person at a terminal, under an AI agent, from the asking agent's own terminal; a denied action; a key or sign-in file |

## Related

- [approve.md](approve.md): lpc approve
- [mail.md](mail.md): lpc mail
- [for-agents.md](for-agents.md): the needs_confirm contract for coding agents
