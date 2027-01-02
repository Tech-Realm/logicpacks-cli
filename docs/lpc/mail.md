# lpc mail

The Email workspace: sign in with your own mail account, then read, search, reply, write with attachments, and let the
AI agent summarise and draft. It runs on your computer (the native `lpmail` server, one per computer, bound to
127.0.0.1) and talks straight to your mail provider. Nothing goes through LogicPacks, and no LogicPacks sign-in is needed.

In the hub (`lpc .`) the **Email** tile opens the same page. It is one Mail page per computer, whichever folder the hub
shows.

## Synopsis

```sh
lpc mail [DIR]                          # open the Mail page (a running one is reused)
lpc mail add [--preset NAME] [--email E] [--password-stdin] [--imap HOST[:PORT[:SEC]]] [--smtp HOST[:PORT[:SEC]]]
             [--login NAME] [--name NAME]
lpc mail add --oauth google|microsoft [--email E] [--device]
lpc mail accounts | lpc mail presets | lpc mail folders | lpc mail drafts | lpc mail tools
lpc mail remove ACCOUNT
lpc mail ls [--folder F] [--page N] [--size N]
lpc mail read UID [--folder F] [--mark-read]
lpc mail search QUERY [--folder F] [--local]
lpc mail save UID N [--out FILE] [--force]
lpc mail summarise [--query Q | --uids 1,2] [--limit N]
lpc mail send --to A [--cc A] [--bcc A] --subject S (--text T | --text-file F|-) [--attach FILE]...
              [--reply-to UID [--reply-all]] [--forward UID] [--folder F] [--dry-run]
lpc mail draft (the same fields as send)
lpc mail pick FILE                      # a person, on a terminal: let the AI agent attach FILE
lpc mail picks
```

Every subcommand takes `--account EMAIL|ID` (default: the first account). The global flags (`--json`, `--yes`,
`--no-input`, `--no-open`) work here too, in any position. `lpc mail --help` prints the same list.

## Sign in

### App password (IMAP/SMTP)

Presets fill in the servers: `gmail`, `outlook`, `icloud`, `fastmail`, `zoho`, `yahoo`, or `custom` (you give the
servers). Without `--preset` lpc picks one from the address (a gmail.com address gets `gmail`, a hotmail.com one `outlook`, ...).

| preset | IMAP | SMTP |
|---|---|---|
| `gmail` | imap.gmail.com:993 tls | smtp.gmail.com:465 tls |
| `outlook` | outlook.office365.com:993 tls | smtp.office365.com:587 starttls |
| `icloud` | imap.mail.me.com:993 tls | smtp.mail.me.com:587 starttls |
| `fastmail` | imap.fastmail.com:993 tls | smtp.fastmail.com:465 tls |
| `zoho` | imap.zoho.com:993 tls | smtp.zoho.com:465 tls |
| `yahoo` | imap.mail.yahoo.com:993 tls | smtp.mail.yahoo.com:465 tls |

`lpc mail presets` prints them with a line on where each provider makes app passwords. Most providers want an app
password, not your normal password (Gmail: turn on 2-Step Verification first). Microsoft has turned password sign-in
off for most accounts: use the Microsoft sign-in below.

`--imap` and `--smtp` take `HOST[:PORT[:tls|starttls|none]]` (ports default to 993 and 465). `none` (no TLS) works
only with a server on this computer. `--login NAME` when the sign-in name is not the address, `--name NAME` for the
sender name.

lpc signs in to both servers before it keeps anything: a wrong password or an unreachable server saves nothing.

### Google or Microsoft sign-in (OAuth)

```sh
lpc mail add --oauth google --email you@example.com  # opens the browser; --no-open prints the link
lpc mail add --oauth microsoft --device               # a code to enter on any device
```

OAuth needs an OAuth client of your own for now: `LPMAIL_GOOGLE_CLIENT_ID` and `LPMAIL_GOOGLE_CLIENT_SECRET`
(Google), or `LPMAIL_MS_CLIENT_ID` (Microsoft). Without it lpc stops with exit 9 and says which one to set. App
passwords work without any of this.

### Where the secrets go (the vault)

- Accounts (addresses, servers, a local cache of message lists and opened messages) live in the `mail` folder of the
  lpc home (`~/.logicpacks/mail`, or `LP_HOME/mail`), with no passwords in it.
- Passwords and OAuth tokens go only into the LogicPacks vault on this computer, encrypted, under names
  `mail:<address>`, each tied to its own mail servers. `lpmail` reaches the vault through a small bridge
  (`python -m lp.lpc.mailvault`) that answers only for `mail:` names, so the mail server cannot read your other keys.
- No secret is printed, logged, put in JSON or on a command line. Pipe an app password in with `--password-stdin`;
  on a terminal lpc asks for it hidden. See [keys.md](keys.md) for the vault.
- `lpc mail accounts` lists the accounts with no secrets. `lpc mail remove ACCOUNT` forgets the account, its vault
  entry and its cache here (it asks first); the mailbox itself is not touched.

## Read and search

```sh
lpc mail ls                                   # newest first, INBOX, 20 a page
lpc mail ls --folder Archive --page 1 --size 50
lpc mail read 4121 --mark-read
lpc mail search "invoice"                     # server-side IMAP search
lpc mail search "invoice" --local             # only the local cache: fast, works with the server down
lpc mail save 4121 0 --out invoice.pdf        # attachment 0 (the first) of message 4121
lpc mail folders
```

`search` has no pages: it gives the newest 50 matches from the server (`total` says how many there are in all), or
the newest 100 from the local cache with `--local`. Narrow the query to see older ones.

Pages count from 0 (the newest). Attachments count from 0 too: `lpc mail read` lists them with their `n`. `save`
does not replace a file that is already there unless you add `--force`.

## Send (always with a confirm)

On a terminal, `lpc mail send` shows the message and asks `Send this to N recipient(s)?`.

Without a terminal (scripts, coding agents) a send needs two steps with the exact same message:

```sh
lpc mail send --to a@example.com --subject "Hi" --text "Hello" --dry-run --json   # shows what would be sent; sends nothing
lpc mail send --to a@example.com --subject "Hi" --text "Hello" --yes --json       # within 30 minutes of the dry run
```

- No terminal and no `--yes`: exit 5 (`needs_confirm`), nothing sent.
- `--yes` with no matching dry run (a different message, too late, or already used): exit 5, nothing sent.
- One dry run is good for one send.

Fields: `--to`, `--cc`, `--bcc` (several addresses go in one value, separated by commas:
`--to "Ann <ann@example.com>, bob@example.com"`), `--subject`, `--text T` or `--text-file F`
(`-` reads stdin), `--attach FILE` (repeat), `--reply-to UID [--reply-all]` (fills in the recipients, `Re:` subject
and the quote), `--forward UID` (with its attachments), `--folder F` (where the replied message is). A copy goes to
your Sent folder unless the provider files one itself.

`lpc mail draft` (same fields) saves a draft that shows on the Mail page as a confirm card. It never sends: a person
presses Send there.

### Attachments in drafts made by agents and scripts

A draft made without a terminal (or with `--json`) follows the agent's attach rules: a file can come only from the
mail workspace folder (`~/.logicpacks/mail`) or be one a person picked with `lpc mail pick FILE`. Keys and sign-ins
(`~/.ssh`, `~/.aws`, `.env` files, the LogicPacks home, browser cookie stores, ...) are never attached. Anything else
gets one plain "not allowed" (exit 13, `forbidden`).

```sh
lpc mail pick ~/Documents/invoice.pdf     # on a terminal: asks whether the agent may attach it; answer y
lpc mail picks --json                     # what is picked: pick token, name, size, path, expires
```

A pick is good for 12 hours. `lpc mail pick` needs a person at a terminal: it has no `--yes`, and without a terminal
it exits 5 (`needs_confirm`). On the Mail page the person attaches files directly with the file picker.

### A person allows every file an agent attaches

On top of the rules above, an AI agent's attachment (a draft or send without a terminal, with `--json`, or under an
agent) needs a person's yes first: exit 5 (`needs_confirm`) with a short `code`; the person runs `lpc approve CODE` or
clicks Allow once / Deny / Allow all for this session on the Mail page. A standing token (`lpc approvals token --scope
mail.attach --folder DIR`) lets an agent attach files from one folder unattended until it expires. Keys and sign-ins
stay refused with any approval. Agents pass a token with `--approval-token T` (or `LPC_APPROVAL_TOKEN`); lpc hands lpmail
the yes for that one message with `--approval-grant CODE` (internal; lpmail re-checks it). See [approvals.md](approvals.md).

### Keys and sign-ins are never mailed

No `lpc mail` command mails a key or a sign-in: not `send`, not a `--dry-run` followed by `--yes`, not `draft`, and
not a reply or forward. This holds for every `--attach FILE` and for `--text-file FILE`, with or without a terminal.
Refused, before lpmail reads the file (exit 13, `forbidden`):

- anything in `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.azure`, `~/.kube`, `~/.config/gcloud`, `~/.config/gh`, and
  `~/.docker/config.json`, `~/.netrc`, `~/.pypirc`, `~/.npmrc`, `~/.git-credentials`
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

The agent can list, read, search and summarise mail, and draft replies. It has no send tool: its drafts (and its
"please send" requests) wait on the Mail page until you press Send on the card.

```sh
lpc mail summarise --query "from:bank" --limit 20     # messages for an AI to summarise
lpc mail tools                                        # the agent's mail tools (JSON schemas)
lpc mail drafts                                       # drafts waiting for a confirm
```

The tools: `mail_accounts`, `mail_folders`, `mail_list`, `mail_search`, `mail_read`, `mail_summarise`, `mail_draft`,
`mail_request_send`, `mail_drafts`, `mail_picks` (the files a person picked for it; the agent cannot pick one itself).

## Options

| option | what it does | status |
|---|---|---|
| `DIR` | any folder; Mail is one page per computer | built |
| `add` | add an account (checked against both servers, then kept in the vault) | built |
| `--preset NAME` | add: `gmail`, `outlook`, `icloud`, `fastmail`, `zoho`, `yahoo`, `custom` | built |
| `--email E` | add: the address (asked on a terminal) | built |
| `--password-stdin` | add: read the app password from stdin | built |
| `--imap HOST[:PORT[:SEC]]`, `--smtp ...` | add: servers for `custom` | built |
| `--login NAME`, `--name NAME` | add: sign-in name, sender name | built |
| `--oauth google\|microsoft` | add: browser sign-in (needs your OAuth client, see above) | built |
| `--device` | add --oauth microsoft: device code instead of the browser | built |
| `accounts`, `presets`, `folders`, `drafts`, `tools` | lists (no secrets) | built |
| `remove ACCOUNT` | forget an account and its cache here (asks) | built |
| `ls`, `read`, `search`, `save`, `summarise` | read mail | built |
| `send`, `draft` | send with a confirm; save a draft for the page | built |
| `pick FILE`, `picks` | a person lets the agent attach a file from outside the workspace (terminal only); the picked files | built |
| `--account EMAIL\|ID` | which account (default: the first) | built |
| `--folder F` | mail folder (default INBOX) | built |
| `--dry-run` | send: show what would be sent and remember it for a later `--yes` | built |
| `--local` | search: the local cache only | built |
| `--force` | save: replace an existing file | built |

## Examples

### Mac and Linux

```sh
lpc mail .
printf '%s\n' "$APP_PASSWORD" | lpc mail add --preset fastmail --email me@fastmail.com --password-stdin
lpc mail add --preset custom --email me@example.com --imap imap.example.com:993:tls --smtp smtp.example.com:465:tls --password-stdin < pw.txt
lpc mail ls --json
lpc mail send --reply-to 4121 --text "Thanks, see you then." --dry-run --json
lpc mail send --reply-to 4121 --text "Thanks, see you then." --yes --json
```

### Windows (PowerShell)

```powershell
lpc mail .
$env:APP_PASSWORD | lpc mail add --preset outlook --email you@example.com --password-stdin
lpc mail search "invoice" --json
lpc mail save 4121 0 --out $HOME\Downloads\invoice.pdf
lpc mail draft --to a@example.com --subject "Notes" --text-file notes.txt
```

## JSON output

With `--json`, stdout is exactly one JSON object on one line, with `"command": "mail"` and `"exit_code"`.

`lpc mail . --json` (the page):

```json
{"ok": true, "kind": "mail", "folder": "<lpc home>/mail", "url": "http://127.0.0.1:<port>/pair#token=<one-time>",
 "port": 50522, "pid": 17455, "reused": false, "ms": 19, "opened": false, "command": "mail", "exit_code": 0}
```

`url` is a one-time link that signs this browser in to the page (it works once); `port` and `pid` are the local
server's; `reused` is true when a running Mail server was reused; `ms` is the time until it was ready; `opened` says
whether a browser was opened.

| subcommand | fields |
|---|---|
| `accounts` | `accounts: [{id, email, name, preset, auth, imap, smtp}]` (no secrets) |
| `add` | `account: {id, email, name, preset, auth, imap, smtp}` |
| `presets` | `presets: [{id, name, imap, smtp, help, oauth, oauth_ready}]` |
| `folders` | `folders: [{name, special, ...}]` |
| `ls` | `folder`, `items: [{uid, from, from_name, subject, date, seen, att}]`, `total`, `page`, `size`, `pages` |
| `search` | `folder`, `query`, `items: [...]` (same fields as `ls`, the newest 50), `total` (all matches on the server), `source: "server"` |
| `search --local` | `query`, `items: [...]` (the newest 100), `source: "cache"` (no `total`) |
| `read` | `uid`, `from`, `to`, `cc`, `subject`, `date`, `message_id`, `in_reply_to`, `text`, `attachments: [{n, name, type, size}]` |
| `save` | `saved` (the path), `name`, `type`, `size` |
| `send --dry-run` | `dry_run: true`, `preview: {to, cc, bcc, subject, text, recipients, attachments, hash}`, `sent: false` |
| `send` | `sent: true`, `result: {recipients, bytes, saved_to}` |
| `draft` | `draft_id`, `sent: false`, `draft.attachment_files: [{name, from, size}]` |
| `pick` | `pick` (the token the agent attaches by), `name`, `size`, `path`, `expires` |
| `picks` | `picks: [{pick, name, size, path, expires}]` |
| `drafts` | `drafts: [{id, subject, to, source, send_requested, ...}]` |
| `summarise` | `messages: [{uid, from, subject, text, ...}]` |
| `tools` | `tools: [{name, description, input_schema}]` |
| `remove` | `removed` (the account id) |

An error has the same shape as every lpc command:

```json
{"ok": false, "error": {"code": "needs_confirm", "message": "sending without a terminal needs a dry run, then --yes",
 "hint": "lpc mail send ... --dry-run, check it, then the same command with --yes"}, "exit_code": 5, "command": "mail"}
```

## Exit codes

| code | name | when |
|---|---|---|
| 0 | ok | done (also a send you declined at the prompt: `"sent": false`) |
| 1 | error | the mail server refused (for example a wrong password) or another failure |
| 2 | usage | unknown subcommand or option, a UID that is not a number, a missing query |
| 5 | needs_confirm | an AI agent or script attaches a file and no person allowed it yet (the answer carries `code`: `lpc approve CODE`); a send without a terminal and without a matching dry run; `remove` without `--yes`; `pick` without a terminal; no app password or address and no terminal to ask |
| 6 | not_found | no mail account yet, no such account, message, draft or file to attach |
| 8 | conflict | `save`: the file is already there (add `--force`) |
| 9 | missing_dependency | no `lpmail` yet (`lpc update` fetches it), or OAuth without an OAuth client set |
| 11 | timeout | the device code sign-in was not approved in time |
| 12 | network | cannot reach the mail server (offline, DNS, refused, timed out, TLS failed) |
| 13 | forbidden | `save` to a refused place (a key folder, a shell startup file, autostart, PATH, a link ...), a key or sign-in file in `--attach` or `--text-file` (any command), `--with-secrets` without a person at a terminal, or a draft made without a terminal that attaches a file outside the mail workspace that nobody picked |

The full table is [exit-codes.md](exit-codes.md).

## Offline

- `lpc mail` never needs the LogicPacks API: it works the same when logicpacks.io does not answer, signed in or not.
- The Mail page, `accounts`, `presets`, `drafts`, `tools` and `search --local` work with no network at all.
- Anything that talks to your mail server (`add`, `ls`, `read`, `search`, `send`, `folders`) exits 12 (`network`)
  when the server cannot be reached, and says which host. `add` saves nothing then; run it again when you are back
  online.
- The `lpmail` binary comes with the other native parts. The first `lpc mail` downloads it (`lpc: getting lpmail ...`)
  from the LogicPacks release files on GitHub, not from the LogicPacks API, so that works even when logicpacks.io
  does not answer. When it is not on this computer and cannot be fetched, `lpc mail` exits 9 (`missing_dependency`)
  with the hint `lpc update`.
