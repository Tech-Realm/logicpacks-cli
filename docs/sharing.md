# Sharing

Everything is shared by invite. Nothing is shared until the other person accepts.

```sh
lp share invoice-reconciliation @ahmed            # a pack (name or space/pack); role read (default) or --role write
lp share ada-packs @ahmed --role write         # a whole space
lp share OPENAI_API_KEY @ahmed --ttl 7d           # a key (use only, never the value; see keys.md)
lp share invoice-reconciliation @ahmed --notify team-discord   # also post the invite to a channel
```

The person invited sees a notice on their next `lp` command (`lp: 1 invite from @ada: pack ... Run lp invites.`), then:

```sh
lp invites                      # incoming and sent (--json)
lp invite accept i_0123456789   # packs/spaces are downloaded; key grants start now and last --ttl
lp invite reject i_0123456789
```

The sender can `lp invite cancel <id>` while it is pending. `lp unshare <thing> @ahmed` removes access immediately
(and cancels pending invites for it). A rejected or cancelled invite gives no access and can't be accepted later.

Roles: `read` (see, download, run checks), `write` (also push to the space), `use` (keys only).

## Notifications

```sh
printf %s "$WEBHOOK_URL" | lp key add TEAM_DISCORD_WEBHOOK --hosts discord.com
lp channel add team-discord --type discord --key TEAM_DISCORD_WEBHOOK
lp notify team-discord "invoice-reconciliation 0.1.1 is out"
lp notify team-discord --run <workflow-run-id>
```

Types: `discord`, `slack` (webhook URL in the vault), `telegram` (`--chat-id`, bot token in the vault), `email` (Resend;
`--to`, `--from`). Channel files hold names and key NAMES only.

## Links (no account needed to join)

```
lp link create my-space/my-pack --single-use --expires 1d     # or --uses 5; a space id; key:STRIPE_SECRET_KEY
lp link create key:STRIPE_SECRET_KEY --key-for 1d --profile read-only
lp link ls | lp link log <id> | lp link revoke <id>
logicpacks join https://logicpacks.io/j/LP-XXXX-XXXX-XXXX   # the other person; no account: their machine joins as a device ~id
```

The code is shown once; the registry keeps only its hash. A wrong, expired, used-up or revoked code is always the same
"not found". Revoking a link stops new joins; people who already joined keep access until `lp unshare` or `lp offboard`.
Key links are signed by your key when you make them; your keyd checks that signature before it serves a call, and the key
value never leaves your machine (keep `lp host up` running). `lp login` on the joined machine later keeps everything it joined.

## Spaces, roles and handles

- Roles: owner, editor (push), viewer (read). `lp space invite <id> @h --role editor`, `lp space role <id> @h viewer`,
  `lp space remove <id> @h`, `lp space leave <id>`, `lp space members <id>`, `lp space transfer <id> @h` (they accept).
- Visibility: `lp space visibility <id> private | unlisted | request-public`. Unlisted: anyone with the id or a link reads it;
  it never shows in search, the directory, stats or your profile.
- `lp pack move <space/pack> <to-space>`: the old ref keeps working; usage and links move with it.
- Handles: `lp handle check <h>`, `lp handle rename <new>` (once per 30 days; the old one redirects and is held for you for 90
  days). Your profile: logicpacks.io/@handle (public spaces and packs only).
- `lp offboard @h --dry-run`, then without `--dry-run`: removes them from every space, pack, key grant and link of yours.
- `lp usage --week`: who fetched your packs (private ones included). Only you see it.

Anything you cannot see answers "not found" (404), never "forbidden", so nobody learns that a private thing exists.
