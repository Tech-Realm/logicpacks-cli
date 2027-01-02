# Email: `lpc mail .` and the Email tile

lpc has an Email workspace: sign in with your own mail account, then read, search, reply, write with attachments,
and let the AI agent summarise and draft. It runs on your computer (the native `lpmail` server, one per computer,
bound to 127.0.0.1). Nothing goes through LogicPacks.

```sh
lpc mail .              # open the Mail page (a running one is reused)
```

In the hub (`lpc .`) the **Email** tile ("read, reply · drafts") opens the same page. It is one Mail page per
computer, whichever folder the hub shows.

## Add an account

App password (IMAP/SMTP). Presets fill in the servers: `gmail`, `outlook`, `icloud`, `fastmail`, `zoho`, `yahoo`,
or `custom`.

```sh
lpc mail add --preset gmail --email you@example.com                  # asks for the app password (hidden)
printf %s "$APP_PASSWORD" | lpc mail add --preset fastmail --email me@fastmail.com --password-stdin
lpc mail add --preset custom --email me@example.com \
  --imap imap.example.com:993:tls --smtp smtp.example.com:465:tls --password-stdin < pw.txt
lpc mail presets                                                  # the presets and their servers
```

`--imap` and `--smtp` take `HOST[:PORT[:tls|starttls|none]]` (defaults 993 and 465). `--login NAME` when the
sign-in name is not the address, `--name NAME` for the sender name. lpc checks the password against both servers
before it keeps anything.

OAuth (browser sign-in) for Google or Microsoft:

```sh
lpc mail add --oauth google --email you@example.com
lpc mail add --oauth microsoft --device          # device code, for a computer without a browser
```

OAuth needs `LPMAIL_GOOGLE_CLIENT_ID` / `LPMAIL_MS_CLIENT_ID` set; app passwords work without them.

### Where the secrets go

Accounts (addresses, servers, a local cache) live in `~/.logicpacks/mail` (`LP_HOME/mail`). Passwords and OAuth
tokens go only into the LogicPacks vault on this computer, under names `mail:<address>`. `lpmail` reaches the vault
through a small bridge (`python -m lp.lpc.mailvault`) that serves only `mail:` names, so it cannot read your other
keys. No secret is printed, logged, or put on a command line. See [keys.md](keys.md) for the vault.

```sh
lpc mail accounts                  # accounts here (no secrets)
lpc mail remove you@example.com       # forget the account and its cache here; asks; the mailbox is not touched
```

## Read and search

```sh
lpc mail ls                                   # newest first, INBOX
lpc mail ls --folder Archive --page 2 --size 50
lpc mail read 4121 --mark-read
lpc mail search "invoice"                     # server-side IMAP search; --local searches the cache
lpc mail save 4121 1 --out invoice.pdf        # attachment 1 of message 4121
lpc mail folders
```

Every command takes `--account EMAIL|ID` (default: the first account).

## Send (always with a confirm)

On a terminal, `lpc mail send` shows the message and asks `Send?`.

Without a terminal (scripts, coding agents) a send needs two steps, with the exact same message:

```sh
lpc mail send --to a@b.c --subject "Hi" --text "Hello" --dry-run --json    # shows what would be sent; sends nothing
lpc mail send --to a@b.c --subject "Hi" --text "Hello" --yes --json        # within 30 minutes of the dry run
```

A `--yes` send with no matching dry run fails with exit 5 (`needs_confirm`). Fields: `--to`, `--cc`, `--bcc`
(repeat them), `--subject`, `--text T` or `--text-file F` (`-` = stdin), `--attach FILE` (repeat),
`--reply-to UID [--reply-all]`, `--forward UID`.

`lpc mail draft` (same fields) saves a draft that shows on the Mail page as a confirm card. It never sends:
a person presses Send.

### Keys and sign-ins are never mailed

No `lpc mail` command mails a key or a sign-in: not `send`, not a `--dry-run` followed by `--yes`, not `draft`, and
not a reply or forward. This holds for every `--attach FILE` and for `--text-file FILE`, with or without a terminal.
Refused, before lpmail reads the file (exit 13, `forbidden`):

- anything in `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.azure`, `~/.kube`, `~/.config/gcloud`, `~/.config/gh`, and
  `~/.docker/config.json`, `~/.netrc`, `~/.pypirc`, `~/.npmrc`, `~/.git-credentials` (on Windows `~` is
  `%USERPROFILE%`, and `%APPDATA%\gcloud` and `%APPDATA%\GitHub CLI` count too)
- the LogicPacks home (`~/.logicpacks`, `$LP_HOME`) except its `mail/` and `spaces/` folders
- key and secret files anywhere: `.env*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_*` (a `.pub` half is fine),
  credentials and vault files
- a symlink or a hard link to any of these (lpc checks the real file)
- any file that holds a private key or a live-looking token (the first MB is scanned, the same rules as `lp scan`)

A person at a terminal can mail one such file anyway with `--with-secrets FILE` naming that exact file. lpc then asks
for a typed `yes`, and `--yes` does not answer it. `--with-secrets` is refused (exit 13) with `--json`, `--no-input`,
or without a terminal, so an agent or a script can never use it.

### Where `lpc mail save` writes

An attachment comes from whoever sent the mail, so `lpc mail save` never writes it where it could run by itself or
replace a key. Refused, before lpmail runs (exit 13, `forbidden`), whether the path comes from `--out` or from the
attachment's own name:

- the key and sign-in folders above (`~/.ssh/authorized_keys` included) and the LogicPacks home except `mail/` and
  `spaces/` (and never the Mail state files there)
- shell startup files anywhere (`.bashrc`, `.zshrc`, `.profile`, `.bash_profile`, `.zprofile`, fish `config.fish`,
  PowerShell profiles), `.env*` and `.envrc`
- `~/.config/autostart`, `LaunchAgents` / `LaunchDaemons`, systemd units, cron folders, the Windows Startup folder,
  `.git/hooks` and `.git/config`, system folders (`/etc`, `/usr`, `/Library`, ...)
- any folder on `PATH`, an existing executable file, and a symbolic link at the destination

## The AI agent and mail

The agent can list, read, search and summarise mail, and draft replies. It never sends: its drafts wait on the Mail
page for you to press Send.

```sh
lpc mail summarise --query "from:bank" --limit 20     # a digest of messages for an AI to summarise
lpc mail tools                                        # the agent's mail tools (JSON schemas)
lpc mail drafts                                       # drafts waiting for a confirm
```

## For agents: `--json` and exit codes

`lpc mail . --json` prints `url` (a one-time link to the page), `port`, `pid`, `reused`, `ms`, `opened`.
Subcommands:

| Command | JSON fields |
|---|---|
| `ls`, `search` | `items: [{uid, from, from_name, subject, date, seen, att}]`, `total`, `page`, `pages` |
| `read` | `uid`, `from`, `to`, `cc`, `subject`, `date`, `text`, `attachments: [{n, name, type, size}]` |
| `send --dry-run` | `preview: {to, cc, bcc, subject, text, recipients, attachments, hash}`, `sent: false` |
| `send` | `sent: true`, `result: {recipients, bytes, saved_to}` |
| `draft` | `draft_id`, `sent: false` |

Exit codes it can return: 0 ok, 1 error, 2 usage, 5 needs_confirm, 6 not_found, 8 conflict,
9 missing_dependency (no `lpmail` yet: `lpc update`), 11 timeout, 12 network, 13 forbidden (a key or sign-in file in
`--attach` or `--text-file`, `--with-secrets` without a person at a terminal, or `save` to a refused place). The full table is
[exit-codes.md](exit-codes.md).
