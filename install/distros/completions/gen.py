#!/usr/bin/env python3
"""Generate lpc's shell completions and man page from ONE command/option table (the SPEC below).

    python3 install/distros/completions/gen.py            write the five files
    python3 install/distros/completions/gen.py --check    exit 1 when a committed file differs from what gen.py makes

Writes (paths relative to the repo root; packagers install these):
    install/distros/completions/lpc.bash   bash   -> /usr/share/bash-completion/completions/lpc
    install/distros/completions/_lpc       zsh    -> /usr/share/zsh/site-functions/_lpc
    install/distros/completions/lpc.fish   fish   -> /usr/share/fish/vendor_completions.d/lpc.fish
    install/distros/completions/lpc.ps1    PowerShell (Register-ArgumentCompleter; dot-source it from $PROFILE)
    docs/lpc/man/lpc.1                     man page (roff) -> /usr/share/man/man1/lpc.1

The table follows the router's commands (lp/lpc/main.py COMMANDS) and each command's SPEC / argparse flags
(lp/lpc/spec.py for agent-help). When a command or flag changes there, change it here and rerun gen.py:
tests/test_lpc_completions.py fails on drift. Standard library only; output is byte-for-byte deterministic.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))

# ------------------------------------------------------------------------------------------------ the table
# Argument / option value kinds: "dir" (complete folders), "file" (complete files), "text" (free text, no completion),
# or a tuple of fixed words.


def opt(flags, help, value=None, metavar=None):
    """An option. flags: "--name" or "-s --long"; value: None (a switch) or a kind; metavar: shown in docs."""
    flags = tuple(flags.split())
    if value is not None and metavar is None:
        metavar = {"dir": "DIR", "file": "FILE", "text": "VALUE"}.get(value if isinstance(value, str) else "", "WORD")
    return {"flags": flags, "help": help, "value": value, "metavar": metavar}


def arg(name, kind, help, optional=False, many=False):
    return {"name": name, "kind": kind, "help": help, "optional": optional, "many": many}


def cmd(name, summary, args=(), opts=(), subs=(), more=None, own_opts=False):
    """own_opts: the command's options are taken only without a subcommand (lpc gpu --hours 2, never lpc gpu ls
    --hours 2); by default a command's options also work after each of its subcommands (lpc note --space S ls)."""
    return {"name": name, "summary": summary, "args": list(args), "opts": list(opts), "subs": list(subs), "more": more,
            "own_opts": own_opts}


DIR = arg("DIR", "dir", "the folder (default: the current folder)", optional=True)
GPUS = ("RTX4090", "RTX5090", "RTX3090", "A100", "H100", "H200", "L40S", "A6000", "A40", "L4", "T4")
SHARE_ROLES = ("viewer", "developer", "full")
GPU_PROVIDERS = ("vast", "pool")
GPU_KEY_PROVIDERS = ("vast", "runpod", "lambda", "tensordock")   # lpc connect / lpc gpu connect: own keys in the local vault
CONNECT_OPTS = [opt("--token-stdin", "read the token from stdin (never pass a token as an argument)"),
              opt("--token-env", "read the token from this environment variable", "text", "VAR"),
              opt("--no-gh", "github: do not import or start a gh login"),
              opt("--device", "github: LogicPacks' own device sign-in (needs LPC_GITHUB_CLIENT_ID)"),
              opt("--allow-delete", "github: also ask for delete_repo (only when you want the agent to delete repos)"),
              opt("--logout", "rm: also sign wrangler / gh out on this computer")]
GPU_KEY_OPTS = [opt("--no-check", "store without asking the provider whether the key works"),
                opt("--token-stdin", "read the key from stdin (never pass a key as an argument)"),
                opt("--token-env", "read the key from this environment variable", "text", "VAR")]
STOP_KINDS = ("hub", "code", "creative", "mail", "spaces")

MAIL_PRESETS = ("gmail", "outlook", "icloud", "fastmail", "zoho", "yahoo", "custom")
NO_BROWSER = opt("--no-browser", "the same as --no-open")
ACCOUNT = opt("--account", "which mail account (default: the first)", "text", "ACCOUNT")
MAIL_WITH_SECRETS = opt("--with-secrets", "a person at a terminal mails this one key-looking file anyway (typed yes)", "file", "FILE")
FOLDER = opt("--folder", "mail folder (default INBOX)", "text", "F")
MAIL_FIELDS = [ACCOUNT, FOLDER,
               opt("--to", "recipient (repeat for more)", "text", "ADDR"),
               opt("--cc", "copy to (repeat for more)", "text", "ADDR"),
               opt("--bcc", "blind copy to (repeat for more)", "text", "ADDR"),
               opt("--subject", "the subject", "text", "S"),
               opt("--text", "the message text", "text", "T"),
               opt("--text-file", "read the message text from this file (- for stdin)", "file"),
               opt("--attach", "attach this file (repeat for more)", "file"),
               opt("--reply-to", "reply to this message UID", "text", "UID"),
               opt("--reply-all", "with --reply-to: reply to everyone"),
               opt("--forward", "forward this message UID", "text", "UID")]
GEN_OPTS = [opt("-m --model", "a model id (lpc gen image --models); own:PROVIDER/... runs on your own key", "text", "MODEL"),
            opt("-o --output", "the file to write", "file"),
            opt("--ratio", "shape, e.g. 1:1, 16:9, 9:16", "text", "RATIO"),
            opt("--size", "quality on credits, e.g. 1K, 2K, 480p", "text", "SIZE"),
            opt("--own", "only your own keys"),
            opt("--credits", "only LogicPacks credits"),
            opt("--models", "list the models you can use here"),
            opt("--ref", "a reference picture (repeat for more)", "file")]

GLOBAL_OPTS = [
    opt("--json", "one JSON object on stdout, nothing else; human text goes to stderr; implies --no-input"),
    opt("-y --yes", "answer yes to every confirm (renting a GPU, creating a repo, deleting)"),
    opt("--no-input", "never prompt; a needed answer fails with exit 5 (implied when stdin is not a terminal)"),
    opt("--no-open", "never open a browser; print the link instead"),
    opt("-h --help", "show help for lpc or for the command"),
]
TOP_ONLY_OPTS = [
    opt("-V --version", "print the lpc and binaries versions"),
]

COMMANDS = [
    cmd("hub", "the LogicPacks page for a folder: code, Creative Studio, terminal, Jupyter, Python, agent (also: lpc DIR)",
        args=[DIR]),
    cmd("code", "the coding workspace for a folder, in the browser; a running one is reused", args=[DIR]),
    cmd("creative", "Creative Studio (image and video) for a folder; a running one is reused", args=[DIR],
        opts=[opt("--port", "a fixed 127.0.0.1 port (default: any free one)", "text", "PORT"),
              opt("--status", "is it running for this folder, where"),
              opt("--stop", "stop this folder's Creative Studio")]),
    cmd("mail", "the email workspace: IMAP/SMTP (app password) or OAuth sign-in, read, search, reply, send with a confirm;"
                " passwords only in the LogicPacks vault. Every subcommand takes --account EMAIL|ID",
        subs=[cmd("open", "open the Mail page (one per computer; a running one is reused; also: lpc mail [DIR])"),
              cmd("add", "add an account (app password checked against both servers, then kept in the vault)",
                  opts=[ACCOUNT,
                        opt("--preset", "the provider", MAIL_PRESETS, "PRESET"),
                        opt("--email", "the address", "text", "EMAIL"),
                        opt("--password-stdin", "read the app password from stdin"),
                        opt("--imap", "HOST[:PORT[:tls|starttls|none]]", "text", "SERVER"),
                        opt("--smtp", "HOST[:PORT[:tls|starttls|none]]", "text", "SERVER"),
                        opt("--login", "the login name, when it is not the address", "text", "NAME"),
                        opt("--name", "the name shown as sender", "text", "NAME"),
                        opt("--oauth", "browser sign-in (needs LPMAIL_GOOGLE_CLIENT_ID / LPMAIL_MS_CLIENT_ID)",
                            ("google", "microsoft"), "PROVIDER"),
                        opt("--device", "with --oauth microsoft: a device code instead of a browser")]),
              cmd("accounts", "accounts on this computer (no secrets)", opts=[ACCOUNT]),
              cmd("presets", "the provider presets", opts=[ACCOUNT]),
              cmd("remove", "forget an account and its cache here (asks; the mailbox is not touched)",
                  args=[arg("ACCOUNT", "text", "the address or id")], opts=[ACCOUNT]),
              cmd("folders", "folders of an account", opts=[ACCOUNT]),
              cmd("ls", "a page of a folder, newest first",
                  opts=[ACCOUNT, FOLDER,
                        opt("--page", "page number (0 first)", "text", "N"),
                        opt("--size", "messages per page", "text", "N")]),
              cmd("read", "one message: headers, text, attachment list",
                  args=[arg("UID", "text", "the message UID")],
                  opts=[ACCOUNT, FOLDER, opt("--mark-read", "mark it read")]),
              cmd("search", "server-side IMAP search (or --local: the cache)",
                  args=[arg("QUERY", "text", "what to look for", many=True)],
                  opts=[ACCOUNT, FOLDER, opt("--local", "search the local cache only")]),
              cmd("save", "save attachment N of a message",
                  args=[arg("UID", "text", "the message UID"), arg("N", "text", "the attachment number")],
                  opts=[ACCOUNT, FOLDER,
                        opt("--out", "the file to write", "file"),
                        opt("--force", "overwrite the file")]),
              cmd("summarise", "a digest of messages for an AI to summarise",
                  opts=[ACCOUNT, FOLDER,
                        opt("--query", "only messages matching this", "text", "Q"),
                        opt("--uids", "only these UIDs, e.g. 1,2", "text", "UIDS"),
                        opt("--limit", "at most N messages", "text", "N")]),
              cmd("send", "send (asks on a TTY; else --dry-run first, then the same command with --yes)",
                  opts=MAIL_FIELDS + [opt("--dry-run", "show what would be sent and remember it; needed before a"
                                                      " non-interactive --yes send"), MAIL_WITH_SECRETS]),
              cmd("draft", "save a draft that shows as a confirm card on the Mail page; never sends",
                  opts=list(MAIL_FIELDS) + [MAIL_WITH_SECRETS]),
              cmd("drafts", "drafts waiting for a confirm", opts=[ACCOUNT]),
              cmd("pick", "a person lets the AI agent attach one file from outside the workspace (terminal only; asks)",
                  args=[arg("FILE", "file", "the file the agent may attach (for 12 hours)")], opts=[ACCOUNT]),
              cmd("picks", "files picked for the agent: pick token, name, size", opts=[ACCOUNT]),
              cmd("tools", "the agent tool list (JSON schemas)", opts=[ACCOUNT])]),
    cmd("gpu", "rent a GPU with your own provider key (or LogicPacks credits) and open a terminal on it; on exit it asks"
               " to stop the machine and shows the cost so far",
        args=[arg("GPU", GPUS + ("any",), "card name, e.g. RTX4090 (default: any, the cheapest reliable card)",
                  optional=True)],
        opts=[opt("--provider", "default: the cheapest ready one (pool = LogicPacks credits)", GPU_PROVIDERS, "P"),
              opt("--max-price", "most dollars per hour (default 1.00; never above the owner's hard ceiling)", "text", "N"),
              opt("--hours", "it stops at the latest after this long (default 4)", "text", "N"),
              opt("--idle", "stop after this many idle minutes on the box (default 30; typing counts; 0 = off)", "text",
                  "MIN"),
              opt("--no-idle-stop", "no idle stop; --hours still holds"),
              opt("--image", "pytorch (default), cuda, base, or a docker image", ("pytorch", "cuda", "base"), "NAME"),
              opt("--disk", "disk GB (default 30)", "text", "GB"),
              opt("--open", "show the terminal in the hub's Terminal tile instead of here"),
              opt("--keep", "with -- COMMAND or --json: leave the GPU running afterwards"),
              opt("--terminal", "a terminal on the GPU (the menu's default)"),
              opt("--sync", "copy this folder to ~/<folder> on the GPU, open the terminal in it, sync both ways"),
              opt("--note", "write GPU-ACCESS.md and .lpc/gpu.json here, open no terminal"),
              opt("--move", "move this workspace (files and agent chats) to the GPU; the hub tab follows it"),
              opt("--with-secrets", "also copy this file although it looks secret", "file", "PATH"),
              opt("--bring-back", "bring the changes back before the stop without asking"),
              opt("--no-bring-back", "stop without bringing changes back")],
        subs=[cmd("ls", "running rentals (also after a crash): id, card, $/h, cost so far, when it stops",
                  opts=[opt("--all", "also ended rentals")]),
              cmd("stop", "stop ID, or --all; returns once the provider no longer lists it",
                  args=[arg("ID", "text", "the rental id (gpu-...)", optional=True)],
                  opts=[opt("--all", "stop every GPU this computer rented"),
                        opt("--bring-back", "bring the changes back before the stop without asking"),
                        opt("--no-bring-back", "stop without bringing changes back")]),
              cmd("ssh", "a terminal on a running rental",
                  args=[arg("ID", "text", "the rental id (gpu-...)")],
                  opts=[opt("--ask-stop", "ask \"Stop the GPU?\" when the terminal ends (the hub tile uses this)")]),
              cmd("sync", "copy this folder up and the GPU's changes back (both ways by default)",
                  args=[arg("ID", "text", "the rental id (gpu-...)")],
                  opts=[opt("--push", "only this folder to the GPU"),
                        opt("--pull", "only the GPU to this folder"),
                        opt("--with-secrets", "also copy this file although it looks secret", "file", "PATH")]),
              cmd("prices", "the cheapest offers now",
                  args=[arg("GPU", GPUS + ("any",), "card name (default: any)", optional=True)],
                  opts=[opt("--provider", "only this provider", GPU_PROVIDERS, "P")]),
              cmd("connect", "connect a GPU provider: store your key in the local vault (never printed)",
                  args=[arg("PROVIDER", GPU_KEY_PROVIDERS, "the provider")],
                  opts=[opt("--no-check", "store without asking the provider whether the key works"),
                        opt("--token-stdin", "read the key from stdin (never pass a key as an argument)"),
                        opt("--token-env", "read the key from this environment variable", "text", "VAR")])],
        more="Anything after -- runs on the GPU (its output is printed), then the GPU stops unless --keep. The options"
             " above are for renting; ls, stop, ssh, sync, prices and connect take only their own.",
        own_opts=True),
    cmd("deploy", "deploy the folder to your Cloudflare (Pages or Workers); prints the live URL and checks it answers"
                  " HTTP 200",
        args=[DIR],
        opts=[opt("--name", "Pages project / Worker name (default: the folder name, then what was used last)", "text", "NAME"),
              opt("--domain", "attach this host on one of your Cloudflare zones", "text", "HOST"),
              opt("--branch", "Pages branch (main = production)", "text", "BRANCH"),
              opt("--preview", "a per-branch preview URL; never touches production"),
              opt("--replace", "point an existing DNS record at this deploy (never done without it)"),
              opt("--no-verify", "do not wait for HTTP 200"),
              opt("--wait", "seconds to wait for HTTP 200 (default 90)", "text", "S")]),
    cmd("push", "push the folder to GitHub with your connection or gh login; makes the repo when it is missing"
                " (private unless you say public); never pushes .env or key files",
        args=[DIR],
        opts=[opt("--name", "repo name for a new repo (default: the folder name)", "text", "NAME"),
              opt("--org", "make the repo in this organization", "text", "ORG"),
              opt("--private", "a new repo is private (the default without a terminal)"),
              opt("--public", "a new repo is public"),
              opt("-m --message", "commit message", "text", "MSG")]),
    cmd("share", "a link to this folder's workspace for a friend, served from this computer through a Cloudflare"
                 " tunnel (runs until Ctrl-C or --stop); without the LogicPacks API it falls back to a quick tunnel and"
                 " says so",
        args=[DIR],
        opts=[opt("--domain", "your own host name: tunnel + DNS made in YOUR Cloudflare account (lpc connect"
                              " cloudflare), removed on stop", "text", "HOST"),
              opt("--role", "which one-time link to print: viewer (read only), developer (shell + edits after you let"
                            " them in), full; default: a viewer and a developer link", SHARE_ROLES, "ROLE"),
              opt("--name", "who the link is for (shown in People)", "text", "NAME"),
              opt("--stop", "end the link (the tunnel, and its DNS record with --domain)"),
              opt("--people", "who joined, who waits to be let in"),
              opt("--approve", "let a waiting developer in", "text", "ID"),
              opt("--kick", "remove someone now (their sign-in ends)", "text", "ID"),
              opt("--invite", "one more one-time link while the share runs", SHARE_ROLES, "ROLE")]),
    cmd("connect", "connect your own Cloudflare or GitHub account; kept in the local key store, never printed",
        opts=CONNECT_OPTS,
        subs=[cmd("cloudflare", "Cloudflare (wrangler sign-in, or a token)", opts=CONNECT_OPTS),
              cmd("github", "GitHub (your gh login, gh's device code, or a token)", opts=CONNECT_OPTS),
              cmd("ls", "what is connected (the default)", opts=CONNECT_OPTS),
              *[cmd(g, "your own %s key for lpc gpu (the local vault)" % g, opts=GPU_KEY_OPTS) for g in GPU_KEY_PROVIDERS],
              cmd("rm", "forget a connection", opts=CONNECT_OPTS,
                  args=[arg("NAME", ("cloudflare", "github"), "the connection")])],
        own_opts=True),
    cmd("gen", "make an image or a video from a prompt, on your own keys or LogicPacks credits; saved in ./creative/",
        subs=[cmd("image", "an image", args=[arg("PROMPT", "text", "what to make", many=True)], opts=list(GEN_OPTS)),
              cmd("video", "a short video", args=[arg("PROMPT", "text", "what to make", many=True)],
                  opts=GEN_OPTS + [opt("-s --seconds", "length in seconds (default: the model's shortest)", "text", "N"),
                                   opt("--start", "a start frame (a picture)", "file"),
                                   opt("--no-wait", "start it and print the job (videos take minutes)")])]),
    cmd("login", "connect your LogicPacks account: opens logicpacks.io, you click Allow, lpc finishes by itself;"
                 " pulls sign-in, credits and vault keys (as lp placeholders, never printed)",
        opts=[NO_BROWSER,
              opt("--with-key", "paste a LogicPacks key from logicpacks.io/access (stdin, never echoed)"),
              opt("--start", "for agents: print {verify_url, user_code} as JSON and return"),
              opt("--finish", "for agents: wait for the sign-in started with --start"),
              opt("--force", "sign in again (another account)")]),
    cmd("logout", "forget the LogicPacks key on this computer"),
    cmd("whoami", "who is signed in: plan, AI / Studio / GPU credits, the account's key names, the API state",
        opts=[opt("--cached", "the last known account, without asking the API")]),
    cmd("credits", "your LogicPacks credits: AI, Studio and GPU (the credits part of whoami)",
        opts=[opt("--cached", "the last known numbers, without asking the API")]),
    cmd("init", "lpc login plus pack init of the folder (.logicpacks/ and LOGICPACKS.md)",
        args=[DIR],
        opts=[opt("--no-login", "set the folder up without signing in"), NO_BROWSER]),
    cmd("spaces", "your spaces (notebooks; the same ledgers as lp and the Mac app), local first",
        opts=[opt("--offline", "no network: local copies only (or LPC_OFFLINE=1)")],
        subs=[cmd("ls", "every space here (and the ones shared with you, when the API answers)",
                  opts=[opt("--refresh", "ask the LogicPacks API again now")]),
              cmd("new", "a new local space",
                  args=[arg("NAME", "text", "the space name")],
                  opts=[opt("--path", "adopt this notes folder as the space (nothing in it is rewritten)", "dir"),
                        opt("--title", "the space title", "text", "TITLE"),
                        opt("--sync", "keep it on your LogicPacks account too (needs the API)")]),
              cmd("open", "open the space in the Spaces page (browser); --json lists its notes",
                  args=[arg("NAME", "text", "main (default), a slug or owner/slug", optional=True)],
                  opts=[opt("--category", "with --json: only this category", "text", "CATEGORY"),
                        opt("--limit", "with --json: at most N notes", "text", "N")]),
              cmd("search", "ranked note search over every space (same as lpc note search)",
                  args=[arg("WORDS", "text", "what to look for", many=True)],
                  opts=[opt("--space", "only this space", "text", "SPACE"),
                        opt("--category", "only this category", "text", "CATEGORY"),
                        opt("--limit", "at most N hits", "text", "N"),
                        opt("--runs", "agent run logs instead of notes"),
                        opt("--sync", "sync shared spaces first (when the API answers)")]),
              cmd("serve", "the local Spaces API and page the hub's Spaces tile uses (127.0.0.1, token)",
                  opts=[opt("--host", "address to listen on (default 127.0.0.1)", "text", "HOST"),
                        opt("--port", "port (default: a free one)", "text", "PORT"),
                        opt("--token", "the token clients send (X-LPC-Token)", "text", "TOKEN"),
                        opt("--state", "write {pid, port, token, url} here once listening", "file"),
                        opt("--idle-min", "stop after this many minutes without a request (0: never)", "text", "MIN")]),
              cmd("stop", "stop the background Spaces page server"),
              cmd("claim", "register this computer's spaces signing key for your account's @handle",
                  opts=[opt("--handle", "the @handle to claim (default: the signed-in account's)", "text", "HANDLE"),
                        opt("--force", "switch from another handle this computer already signs as")]),
              cmd("import-check", "read-only dry run: how a notes folder maps into a space; writes nothing",
                  args=[arg("DIR", "dir", "notes folder (required unless LPC_NOTES_DIR is set)", optional=True)],
                  opts=[opt("--name", "the space name the adopt would use (default notes)", "text", "SLUG"),
                        opt("--limit", "sample paths per issue", "text", "N"),
                        opt("--no-api", "do not ask the LogicPacks API")]),
              cmd("import", "copy a notes folder into its own space, lossless and idempotent",
                  opts=[opt("--from", "where the notes come from", ("cherry",), "KIND"),
                        opt("--source", "the notes folder (default LPC_NOTES_DIR)", "dir", "DIR"),
                        opt("--name", "the space to import into (default cherry)", "text", "SLUG"),
                        opt("--dry-run", "report only; write nothing"),
                        opt("--into", "write into this LogicPacks home", "dir", "LP_HOME"),
                        opt("--limit", "sample paths per leftover class", "text", "N"),
                        opt("--no-git", "do not commit the import in the space's git")])]),
    cmd("approve", "allow or deny what an AI agent asked for (a person, at a terminal)",
        args=[arg("CODE", "text", "the code from the agent's needs_confirm answer")]),
    cmd("approvals", "approvals for AI agents: pending codes, scoped expiring tokens, revoke, audit log",
        subs=[cmd("pending", "codes waiting for a person"),
              cmd("ls", "tokens (never shown in full) and allow-all sessions"),
              cmd("token", "make a scoped, expiring token (a person at a terminal; shown once)",
                  opts=[opt("--scope", "what it allows", ("mail.attach",), "SCOPE"),
                        opt("--folder", "files under this folder only", "dir", "DIR"),
                        opt("--expires", "30m, 2h (default), 1d; at most 7d", "text", "DUR")]),
              cmd("revoke", "stop a token now", args=[arg("ID", "text", "the token id, or all")]),
              cmd("end", "end an allow-all session grant", args=[arg("SESSION", "text", "the session")]),
              cmd("log", "the approvals audit log", opts=[opt("--limit", "the last N lines", "text", "N")])]),
    cmd("keys", "your own AI and provider keys (lpc keys providers lists them) in this computer's vault; never printed",
        opts=[opt("--stdin", "add: read the key from stdin (never pass a key as an argument)"),
              opt("--from-env", "add: read the key from this environment variable", "text", "VAR"),
              opt("--no-check", "add: skip the provider's free key check")],
        subs=[cmd("ls", "the keys here (masked) and what each one serves"),
              cmd("add", "keep a provider key (asked for hidden; or --stdin / --from-env)",
                  args=[arg("PROVIDER", "text", "the provider (lpc keys providers lists them)")]),
              cmd("rm", "forget a provider key on this computer (asks)", args=[arg("PROVIDER", "text", "the provider")]),
              cmd("providers", "what you can bring a key for"),
              cmd("own", "the same as lpc keys ... (older form): ls | add PROVIDER | rm PROVIDER | providers",
                  args=[arg("ACTION", ("ls", "add", "rm", "providers"), "what to do"),
                        arg("PROVIDER", "text", "the provider (add, rm)", optional=True)])]),
    cmd("note", "notes in your spaces (main by default; --space S, or write space:note); notes never hold secrets",
        opts=[opt("--space", "main (default), a slug or owner/slug", "text", "SPACE"),
              opt("--offline", "no network: local copies only (or LPC_OFFLINE=1)")],
        subs=[cmd("ls", "notes of a space, newest first",
                  opts=[opt("--category", "only this category", "text", "CATEGORY"),
                        opt("--limit", "at most N notes", "text", "N"),
                        opt("--runs", "agent run logs instead of notes")]),
              cmd("read", "a note and its comments", args=[arg("NOTE", "text", "name, title or space:note")]),
              cmd("new", "a new note (body from --body, --file or stdin)",
                  args=[arg("TITLE", "text", "the note title (several words are joined)", optional=True, many=True)],
                  opts=[opt("--body", "the note text", "text", "TEXT"),
                        opt("--file", "read the note text from this file", "file"),
                        opt("--category", "the category", "text", "CATEGORY"),
                        opt("--tags", "comma-separated tags", "text", "TAGS"),
                        opt("--link", "a link to keep with the note", "text", "URL")]),
              cmd("edit", "change a note (no flags at a terminal: $EDITOR)",
                  args=[arg("NOTE", "text", "name, title or space:note")],
                  opts=[opt("--body", "the new text", "text", "TEXT"),
                        opt("--file", "read the new text from this file", "file"),
                        opt("--append", "add this text at the end", "text", "TEXT"),
                        opt("--title", "a new title", "text", "TITLE"),
                        opt("--category", "a new category", "text", "CATEGORY"),
                        opt("--tags", "new comma-separated tags", "text", "TAGS")]),
              cmd("search", "ranked hits with a path and a snippet, over every space here",
                  args=[arg("WORDS", "text", "what to look for", many=True)],
                  opts=[opt("--limit", "at most N hits", "text", "N"),
                        opt("--category", "only this category", "text", "CATEGORY"),
                        opt("--runs", "agent run logs instead of notes"),
                        opt("--sync", "sync shared spaces first (when the API answers)")]),
              cmd("comment", "comment on a note",
                  args=[arg("NOTE", "text", "name, title or space:note"),
                        arg("TEXT", "text", "the comment (or --body)", optional=True, many=True)],
                  opts=[opt("--body", "the comment text", "text", "TEXT"),
                        opt("--kind", "what it is", ("comment", "issue", "fix", "run"), "KIND")])]),
    cmd("doctor", "what this computer has: binaries, keys (never shown), tools, ports, the LogicPacks API",
        opts=[opt("--timeout", "seconds for all network checks together (default 1.5)", "text", "S"),
              opt("--fetch", "first download the native parts this lpc pins (sha256-checked)")]),
    cmd("update", "get the newest native binaries for this computer (sha256-checked)",
        opts=[opt("--version", "a given binaries version", "text", "V")]),
    cmd("stop", "stop the local servers of a folder (or all of them)",
        args=[DIR],
        opts=[opt("--all", "every folder"),
              opt("--kind", "only servers of this kind", STOP_KINDS, "KIND")]),
    cmd("version", "lpc and binaries versions"),
    cmd("tool", "(for the workspace agent) run one Cloudflare/GitHub connection tool: the JSON request on stdin or in"
                " $LPC_TOOL_REQ; deletes run only after the person confirms on the card",
        opts=[opt("--list", "the tools that need a confirm")]),
    cmd("agent-help", "every command, flag, exit code and JSON shape, for coding agents (--json: as a schema)",
        opts=[opt("--llms", "print llms.txt"),
              opt("--agents-md", "print the AGENTS.md snippet")]),
    cmd("help", "the short help (same as lpc --help)"),
]

EXIT_CODES = [
    (0, "success"),
    (1, "failed (anything not covered below)"),
    (2, "bad command, option or argument"),
    (3, "needs a LogicPacks sign-in (lpc login)"),
    (4, "the LogicPacks API is not answering (own keys and local models still work)"),
    (5, "needs a confirm or an answer, and lpc may not prompt (rerun with --yes or pass the value)"),
    (6, "the thing named does not exist"),
    (7, "out of credits, over a limit or rate-limited"),
    (8, "busy or already exists (another lpc holds the lock, name taken)"),
    (9, "a tool, binary or provider key this needs is not on this computer"),
    (10, "not in this build or not on this OS yet"),
    (11, "timed out waiting"),
    (12, "a remote service (GitHub, Cloudflare, a provider) is unreachable"),
    (13, "signed in, but the key or role may not do this"),
    (14, "another program named lpc comes first in PATH (the CUPS printer command /usr/sbin/lpc)"),
    (130, "stopped by Ctrl-C / SIGINT"),
    (143, "stopped by SIGTERM (SIGHUP: exit 129); what it started was stopped first"),
]

ENVIRONMENT = [
    ("LPC_JSON", "=1 is the same as --json"),
    ("LPC_YES", "=1 is the same as --yes"),
    ("LPC_NO_INPUT", "=1 is the same as --no-input"),
    ("LPC_NO_BROWSER", "=1 is the same as --no-open"),
    ("LPC_OFFLINE", "=1: spaces and notes use local copies only"),
    ("LPC_API_BASE", "the LogicPacks API base URL (default https://api.logicpacks.io)"),
    ("LPC_PREFER", "credits: use LogicPacks credits before own provider keys"),
    ("LP_HOME", "the state folder (default ~/.logicpacks)"),
]

FILES = [
    ("~/.logicpacks/", "lpc's state: account, servers, spaces"),
    ("~/.logicpacks/bin/", "the native binaries lpc runs (lpws, m70, cloudflared), sha256-checked"),
    ("DIR/.logicpacks/", "the folder's pack (made on the first run in a folder, with LOGICPACKS.md)"),
]

EXAMPLES = [
    ("lpc .", "open the LogicPacks page for this folder"),
    ("lpc code . --no-open --json", "start the coding workspace and print its link as JSON"),
    ("lpc login --no-open", "sign in from an ssh session: prints a link and a code"),
    ("lpc gen image \"a red fox in snow\" -o fox.png", "make an image"),
    ("lpc gpu RTX4090 --yes", "rent an RTX 4090 and open a terminal on it"),
    ("lpc note search \"deploy steps\" --json", "search your notes"),
    ("lpc stop --all", "stop every local server"),
]

MAN_DATE = "2026-12-31"     # bump by hand with real changes (a date from the clock would make the files drift)
NAME_LINE = "LogicPacks on your own computer: code, Creative Studio, GPUs, deploys, sharing and notes"

OUTPUTS = {
    "bash": "install/distros/completions/lpc.bash",
    "zsh": "install/distros/completions/_lpc",
    "fish": "install/distros/completions/lpc.fish",
    "powershell": "install/distros/completions/lpc.ps1",
    "man": "docs/lpc/man/lpc.1",
}

HEADER = "Generated by install/distros/completions/gen.py from its command table. Do not edit by hand: change gen.py and rerun it."


# ------------------------------------------------------------------------------------------------ helpers
def names():
    return [c["name"] for c in COMMANDS]


def command(name):
    for c in COMMANDS:
        if c["name"] == name:
            return c
    raise KeyError(name)


def offered_opts(c, s=None):
    """The options (besides the global ones) that lpc C [S] takes: the subcommand's own, plus the command's unless
    the command's are its own only (own_opts)."""
    if s is None:
        return list(c["opts"])
    return ([] if c["own_opts"] else list(c["opts"])) + list(s["opts"])


def all_flags(opts):
    return [f for o in opts for f in o["flags"]]


def usage(c, parent=None):
    parts = ["lpc"] + ([parent["name"]] if parent else []) + [c["name"]]
    if c["subs"] and c["args"]:
        parts.append("[%s | %s]" % (c["args"][0]["name"], "|".join(s["name"] for s in c["subs"])))
        return " ".join(parts)
    if c["subs"]:
        parts.append("|".join(s["name"] for s in c["subs"]))
    for a in c["args"]:
        t = a["name"] + ("..." if a["many"] else "")
        parts.append("[%s]" % t if a["optional"] else t)
    return " ".join(parts)


def value_kind_word(v):
    """bash/fish encoding of a value kind: dir | file | text | words:a b c."""
    if isinstance(v, tuple):
        return "words:" + " ".join(v)
    return v


def contexts():
    """(cmd, sub_or_None, node) for every command and subcommand."""
    for c in COMMANDS:
        yield c, None, c
        for s in c["subs"]:
            yield c, s, s


def check_table():
    seen = set()
    for c in COMMANDS:
        assert c["name"] not in seen, "duplicate command %s" % c["name"]
        seen.add(c["name"])
        # a command with subcommands may also take ONE optional leading argument (lpc gpu [GPU] | lpc gpu ls ...):
        # its words are offered next to the subcommands, and after it only options follow
        assert not (c["subs"] and c["args"]) or (len(c["args"]) == 1 and c["args"][0]["optional"]
                                                  and not c["args"][0]["many"]), \
            "%s: with subcommands, only one optional (non-repeating) argument is supported" % c["name"]
        for s in c["subs"]:
            assert not s["subs"], "only one level of subcommands"
        glob = set(all_flags(GLOBAL_OPTS))
        for node in [c] + c["subs"]:
            for o in node["opts"]:
                for f in o["flags"]:
                    assert f not in glob, "%s %s shadows a global option" % (c["name"], f)
            for i, a in enumerate(node["args"]):
                assert not a["many"] or i == len(node["args"]) - 1, "only the last argument may repeat"


# ------------------------------------------------------------------------------------------------ bash
def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def gen_bash():
    L = []
    w = L.append
    w("# bash completion for lpc (LogicPacks)                     -*- shell-script -*-")
    w("# " + HEADER)
    w("# Install: /usr/share/bash-completion/completions/lpc, or `source lpc.bash` from ~/.bashrc. Works in bash 3.2+.")
    w("")
    w("_lpc_commands=%s" % sh_quote(" ".join(names())))
    w("")
    # subcommands
    w("# the subcommands of a command (empty: none)")
    w("_lpc_subs() {")
    w("    case \"$1\" in")
    for c in COMMANDS:
        if c["subs"]:
            w("        %s) echo %s ;;" % (c["name"], sh_quote(" ".join(s["name"] for s in c["subs"]))))
    w("    esac")
    w("}")
    w("")
    # options offered
    w("# the options of a command (and subcommand), the global ones included")
    w("_lpc_opts() {")
    w("    local g=%s" % sh_quote(" ".join(all_flags(GLOBAL_OPTS))))
    w("    case \"$1/$2\" in")
    w("        /) echo \"$g %s\" ;;" % " ".join(all_flags(TOP_ONLY_OPTS)))
    for c, s, node in contexts():
        flags = all_flags(offered_opts(c, s))
        pat = "%s/%s" % (c["name"], s["name"] if s else "")
        w("        %s) echo \"$g%s\" ;;" % (pat, (" " + " ".join(flags)) if flags else ""))
    w("        *) echo \"$g\" ;;")
    w("    esac")
    w("}")
    w("")
    # option value kinds
    w("# what the option in $3 takes in command $1 (subcommand $2): dir | file | text | words:... (empty: a switch)")
    w("_lpc_optkind() {")
    w("    case \"$1/$2/$3\" in")
    for c, s, node in contexts():
        for o in node["opts"]:
            if o["value"] is None:
                continue
            for f in o["flags"]:
                pat = "%s/%s/%s" % (c["name"], ("" if c["own_opts"] else "*") if s is None else s["name"], f)
                w("        %s) echo %s ;;" % (pat, sh_quote(value_kind_word(o["value"]))))
    w("    esac")
    w("}")
    w("")
    # positional kinds
    w("# what positional argument number $3 (0-based, after the command and subcommand) of $1 $2 takes")
    w("_lpc_poskind() {")
    w("    case \"$1/$2/$3\" in")
    for c, s, node in contexts():
        if node["subs"] and not node["args"]:
            continue
        for i, a in enumerate(node["args"]):
            idx = "*" if a["many"] else str(i)
            if a["many"] and i:
                idx = "*"   # simple: repeating last argument
            w("        %s/%s/%s) echo %s ;;" % (c["name"], s["name"] if s else "", idx, sh_quote(value_kind_word(a["kind"]))))
    w("    esac")
    w("}")
    w("")
    w("_lpc_reply() {")
    w("    # complete $2 as kind $1")
    w("    local IFS=$'\\n' kind=\"$1\" cur=\"$2\"")
    w("    case \"$kind\" in")
    w("        dir)")
    w("            type compopt >/dev/null 2>&1 && compopt -o filenames 2>/dev/null")
    w("            COMPREPLY+=( $(compgen -d -- \"$cur\") ) ;;")
    w("        file)")
    w("            type compopt >/dev/null 2>&1 && compopt -o filenames 2>/dev/null")
    w("            COMPREPLY+=( $(compgen -f -- \"$cur\") ) ;;")
    w("        words:*)")
    w("            IFS=$' \\n'")
    w("            COMPREPLY+=( $(compgen -W \"${kind#words:}\" -- \"$cur\") ) ;;")
    w("    esac")
    w("}")
    w("")
    w("_lpc() {")
    w("    local cur prev w kind cmd='' sub='' npos=0 i=1 subs")
    w("    COMPREPLY=()")
    w("    cur=\"${COMP_WORDS[COMP_CWORD]}\"")
    w("    prev=''")
    w("    [ \"$COMP_CWORD\" -gt 0 ] && prev=\"${COMP_WORDS[COMP_CWORD-1]}\"")
    w("    # walk the words before the cursor: command, subcommand, positional count; skip option values")
    w("    while [ \"$i\" -lt \"$COMP_CWORD\" ]; do")
    w("        w=\"${COMP_WORDS[i]}\"")
    w("        case \"$w\" in")
    w("            --) return 0 ;;")
    w("            -*)")
    w("                kind=\"$(_lpc_optkind \"$cmd\" \"$sub\" \"$w\")\"")
    w("                [ -n \"$kind\" ] && i=$((i + 1)) ;;")
    w("            *)")
    w("                if [ -z \"$cmd\" ]; then")
    w("                    case \" $_lpc_commands \" in")
    w("                        *\" $w \"*) cmd=\"$w\" ;;")
    w("                        *) cmd=hub; npos=1 ;;   # lpc DIR is the hub of DIR")
    w("                    esac")
    w("                elif [ -z \"$sub\" ] && [ -n \"$(_lpc_subs \"$cmd\")\" ]; then")
    w("                    case \" $(_lpc_subs \"$cmd\") \" in")
    w("                        *\" $w \"*) sub=\"$w\" ;;")
    w("                        *) npos=$((npos + 1)) ;;")
    w("                    esac")
    w("                else")
    w("                    npos=$((npos + 1))")
    w("                fi ;;")
    w("        esac")
    w("        i=$((i + 1))")
    w("    done")
    w("    # the value of an option")
    w("    case \"$prev\" in")
    w("        -*)")
    w("            kind=\"$(_lpc_optkind \"$cmd\" \"$sub\" \"$prev\")\"")
    w("            if [ -n \"$kind\" ]; then _lpc_reply \"$kind\" \"$cur\"; return 0; fi ;;")
    w("    esac")
    w("    case \"$cur\" in")
    w("        -*)")
    w("            COMPREPLY=( $(compgen -W \"$(_lpc_opts \"$cmd\" \"$sub\")\" -- \"$cur\") )")
    w("            return 0 ;;")
    w("    esac")
    w("    if [ -z \"$cmd\" ]; then")
    w("        COMPREPLY=( $(compgen -W \"$_lpc_commands\" -- \"$cur\") )")
    w("        _lpc_reply dir \"$cur\"")
    w("        return 0")
    w("    fi")
    w("    subs=\"$(_lpc_subs \"$cmd\")\"")
    w("    if [ -n \"$subs\" ] && [ -z \"$sub\" ]; then")
    w("        # the subcommands, plus the words of the command's own optional argument when it has one (lpc gpu RTX4090)")
    w("        if [ \"$npos\" -eq 0 ]; then")
    w("            COMPREPLY=( $(compgen -W \"$subs\" -- \"$cur\") )")
    w("            kind=\"$(_lpc_poskind \"$cmd\" '' 0)\"")
    w("            [ -n \"$kind\" ] && _lpc_reply \"$kind\" \"$cur\"")
    w("        fi")
    w("        return 0")
    w("    fi")
    w("    kind=\"$(_lpc_poskind \"$cmd\" \"$sub\" \"$npos\")\"")
    w("    [ -n \"$kind\" ] && _lpc_reply \"$kind\" \"$cur\"")
    w("    return 0")
    w("}")
    w("")
    w("if type compopt >/dev/null 2>&1; then")
    w("    complete -F _lpc lpc")
    w("else")
    w("    complete -o filenames -F _lpc lpc")
    w("fi")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ zsh
def zq(s):
    """Single-quote for zsh."""
    return "'" + s.replace("'", "'\\''") + "'"


def zdesc(s):
    """Text inside an _arguments [description]."""
    return s.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace(":", "\\:")


def zaction(kind):
    if kind == "dir":
        return "_directories"
    if kind == "file":
        return "_files"
    if isinstance(kind, tuple):
        return "(" + " ".join(kind) + ")"
    return " "


def zcall(kind):
    """A command that adds the words of an argument kind (for _wanted)."""
    if kind == "dir":
        return "_directories"
    if kind == "file":
        return "_files"
    if isinstance(kind, tuple):
        return "compadd -- " + " ".join(kind)
    return "_message " + zq("text")


def zopt_specs(opts):
    out = []
    for o in opts:
        fl = o["flags"]
        tail = ""
        if o["value"] is not None:
            tail = ":%s:%s" % (o["metavar"].lower(), zaction(o["value"]))
        d = "[" + zdesc(o["help"]) + "]"
        if len(fl) == 1:
            out.append(zq(fl[0] + d + tail))
        else:
            excl = "(" + " ".join(fl) + ")"
            out.append(zq(excl) + "{" + ",".join(fl) + "}" + zq(d + tail))
    return out


def zarg_specs(args):
    out = []
    for i, a in enumerate(args):
        n = "*" if a["many"] else str(i + 1)
        opt_colon = ":" if a["optional"] and not a["many"] else ""
        out.append(zq("%s:%s%s:%s" % (n, opt_colon, a["name"].lower(), zaction(a["kind"]))))
    return out


def zfn(name):
    return "_lpc_cmd_" + name.replace("-", "_")


def gen_zsh():
    L = []
    w = L.append
    ind = "    "

    def args_block(specs, prefix=ind * 2):
        return (" \\\n" + prefix).join(specs)

    w("#compdef lpc")
    w("# zsh completion for lpc (LogicPacks)")
    w("# " + HEADER)
    w("# Install: put this file in a folder on $fpath (e.g. /usr/share/zsh/site-functions/_lpc), or `source` it after compinit.")
    w("")
    w("_lpc_commands() {")
    w(ind + "local -a cmds")
    w(ind + "cmds=(")
    for c in COMMANDS:
        w(ind * 2 + zq(c["name"].replace(":", "\\:") + ":" + c["summary"]))
    w(ind + ")")
    w(ind + "_describe -t commands 'lpc command' cmds")
    w("}")
    w("")
    gspecs = zopt_specs(GLOBAL_OPTS)
    for c in COMMANDS:
        w("%s() {" % zfn(c["name"]))
        cspecs = gspecs + zopt_specs(c["opts"])
        if not c["subs"]:
            w(ind + "_arguments \\")
            w(ind * 2 + args_block(cspecs + zarg_specs(c["args"])))
            w("}")
            w("")
            continue
        w(ind + "local curcontext=\"$curcontext\" state state_descr line ret=1")
        w(ind + "typeset -A opt_args")
        w(ind + "_arguments -C \\")
        w(ind * 2 + args_block(cspecs + [zq("1: :->sub"), zq("*:: :->subargs")]) + " && ret=0")
        w(ind + "case $state in")
        w(ind * 2 + "sub)")
        w(ind * 3 + "local -a subs")
        w(ind * 3 + "subs=(")
        for s in c["subs"]:
            w(ind * 4 + zq(s["name"] + ":" + s["summary"]))
        w(ind * 3 + ")")
        w(ind * 3 + "_describe -t subcommands %s subs && ret=0" % zq("lpc %s subcommand" % c["name"]))
        for a in c["args"]:
            w(ind * 3 + "_wanted %s expl %s %s && ret=0" % (zq(a["name"].lower()), zq(a["name"].lower()), zcall(a["kind"])))
        w(ind * 3 + ";;")
        w(ind * 2 + "subargs)")
        w(ind * 3 + "curcontext=\"${curcontext%:*:*}:lpc-" + c["name"] + "-$words[1]:\"")
        w(ind * 3 + "case $words[1] in")
        for s in c["subs"]:
            specs = gspecs + zopt_specs(offered_opts(c, s)) + zarg_specs(s["args"])
            w(ind * 4 + "%s)" % s["name"])
            w(ind * 5 + "_arguments \\")
            w(ind * 6 + args_block(specs, ind * 6) + " && ret=0")
            w(ind * 5 + ";;")
        w(ind * 4 + "*)")
        if c["args"]:
            w(ind * 5 + "# after the command's own argument only its options follow")
            w(ind * 5 + "_arguments \\")
            w(ind * 6 + args_block(cspecs, ind * 6) + " && ret=0")
        else:
            w(ind * 5 + "_message 'no more arguments'")
        w(ind * 5 + ";;")
        w(ind * 3 + "esac")
        w(ind * 3 + ";;")
        w(ind + "esac")
        w(ind + "return ret")
        w("}")
        w("")
    w("_lpc() {")
    w(ind + "local curcontext=\"$curcontext\" state state_descr line ret=1")
    w(ind + "typeset -A opt_args")
    w(ind + "_arguments -C \\")
    w(ind * 2 + args_block(gspecs + zopt_specs(TOP_ONLY_OPTS) + [zq("1: :->command"), zq("*:: :->args")]) + " && ret=0")
    w(ind + "case $state in")
    w(ind * 2 + "command)")
    w(ind * 3 + "_alternative 'commands:lpc command:_lpc_commands' 'directories:folder:_directories' && ret=0")
    w(ind * 3 + ";;")
    w(ind * 2 + "args)")
    w(ind * 3 + "curcontext=\"${curcontext%:*:*}:lpc-$words[1]:\"")
    w(ind * 3 + "case $words[1] in")
    for c in COMMANDS:
        w(ind * 4 + "%s) %s && ret=0 ;;" % (c["name"], zfn(c["name"])))
    w(ind * 4 + "*) _arguments \\")
    w(ind * 6 + args_block(gspecs, ind * 6) + " && ret=0 ;;   # lpc DIR: the hub of DIR")
    w(ind * 3 + "esac")
    w(ind * 3 + ";;")
    w(ind + "esac")
    w(ind + "return ret")
    w("}")
    w("")
    w("if [ \"$funcstack[1]\" = \"_lpc\" ]; then")
    w(ind + "_lpc \"$@\"")
    w("else")
    w(ind + "compdef _lpc lpc")
    w("fi")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ fish
def fq(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fish_value(o):
    """complete(1) flags for an option's value."""
    v = o["value"]
    if v is None:
        return ""
    if v == "dir":
        return " -x -a '(__fish_complete_directories (commandline -ct))'"
    if v == "file":
        return " -r -F"
    if isinstance(v, tuple):
        return " -x -a %s" % fq(" ".join(v))
    return " -x"


def fish_flags(o):
    parts = []
    for f in o["flags"]:
        if f.startswith("--"):
            parts.append("-l " + f[2:])
        else:
            parts.append("-s " + f[1:])
    return " ".join(parts)


def gen_fish():
    L = []
    w = L.append
    value_opts = sorted({f for _c, _s, node in contexts() for o in node["opts"] if o["value"] is not None for f in o["flags"]})
    w("# fish completion for lpc (LogicPacks)")
    w("# " + HEADER)
    w("# Install: /usr/share/fish/vendor_completions.d/lpc.fish, or ~/.config/fish/completions/lpc.fish")
    w("")
    w("# the positional words after lpc on the command line (option values skipped)")
    w("function __lpc_pos")
    w("    set -l toks (commandline -opc)")
    w("    set -e toks[1]")
    w("    set -l skip 0")
    w("    for t in $toks")
    w("        if test $skip -eq 1")
    w("            set skip 0")
    w("            continue")
    w("        end")
    w("        switch $t")
    w("            case %s" % " ".join(value_opts))
    w("                set skip 1")
    w("            case '-*'")
    w("            case '*'")
    w("                echo $t")
    w("        end")
    w("    end")
    w("end")
    w("")
    w("# __lpc_ctx N WORDS...: the positional words start with WORDS and N more follow")
    w("function __lpc_ctx")
    w("    set -l n $argv[1]")
    w("    set -e argv[1]")
    w("    set -l p (__lpc_pos)")
    w("    test (count $p) -eq (math (count $argv) + $n); or return 1")
    w("    set -l i 1")
    w("    for a in $argv")
    w("        test \"$p[$i]\" = \"$a\"; or return 1")
    w("        set i (math $i + 1)")
    w("    end")
    w("end")
    w("")
    w("# __lpc_in WORDS...: the positional words start with WORDS")
    w("function __lpc_in")
    w("    set -l p (__lpc_pos)")
    w("    test (count $p) -ge (count $argv); or return 1")
    w("    set -l i 1")
    w("    for a in $argv")
    w("        test \"$p[$i]\" = \"$a\"; or return 1")
    w("        set i (math $i + 1)")
    w("    end")
    w("end")
    w("")
    w("# __lpc_nosub CMD SUBS...: the command is CMD and no subcommand of SUBS follows it")
    w("function __lpc_nosub")
    w("    set -l p (__lpc_pos)")
    w("    test (count $p) -ge 1; and test \"$p[1]\" = \"$argv[1]\"; or return 1")
    w("    test (count $p) -lt 2; and return 0")
    w("    not contains -- $p[2] $argv[2..-1]")
    w("end")
    w("")
    w("complete -c lpc -f")
    w("")
    w("# options for every command")
    for o in GLOBAL_OPTS:
        w("complete -c lpc %s -d %s" % (fish_flags(o), fq(o["help"])))
    for o in TOP_ONLY_OPTS:
        w("complete -c lpc -n '__lpc_ctx 0' %s -d %s" % (fish_flags(o), fq(o["help"])))
    w("")
    w("# commands, or a folder (lpc DIR opens the hub of DIR)")
    for c in COMMANDS:
        w("complete -c lpc -n '__lpc_ctx 0' -a %s -d %s" % (c["name"], fq(c["summary"])))
    w("complete -c lpc -n '__lpc_ctx 0' -a '(__fish_complete_directories (commandline -ct))'")
    for c in COMMANDS:
        w("")
        w("# lpc %s" % c["name"])
        cond = "__lpc_in " + c["name"]
        if c["own_opts"] and c["subs"]:
            cond = "__lpc_nosub %s %s" % (c["name"], " ".join(s["name"] for s in c["subs"]))
        for o in c["opts"]:
            w("complete -c lpc -n %s %s%s -d %s" % (fq(cond), fish_flags(o), fish_value(o), fq(o["help"])))
        for s in c["subs"]:
            w("complete -c lpc -n %s -a %s -d %s" % (fq("__lpc_ctx 0 " + c["name"]), s["name"], fq(s["summary"])))
        for s in c["subs"]:
            ctx = c["name"] + " " + s["name"]
            for o in s["opts"]:
                w("complete -c lpc -n %s %s%s -d %s" % (fq("__lpc_in " + ctx), fish_flags(o), fish_value(o), fq(o["help"])))
        for _c, s, node in [(c, None, c)] + [(c, s, s) for s in c["subs"]]:
            ctx = c["name"] + ((" " + s["name"]) if s else "")
            for i, a in enumerate(node["args"]):
                if a["kind"] == "text":
                    continue
                if a["kind"] == "dir":
                    what = "'(__fish_complete_directories (commandline -ct))'"
                elif a["kind"] == "file":
                    what = "'(__fish_complete_path (commandline -ct))'"
                else:
                    what = fq(" ".join(a["kind"]))
                cond = ("__lpc_in " + ctx) if a["many"] else ("__lpc_ctx %d %s" % (i, ctx))
                w("complete -c lpc -n %s -a %s -d %s" % (fq(cond), what, fq(a["help"])))
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ PowerShell
def pq(s):
    return "'" + s.replace("'", "''") + "'"


def ps_kind(v):
    if v is None:
        return "''"
    if isinstance(v, tuple):
        return pq("words:" + " ".join(v))
    return pq(v)


def ps_opts(opts, ind):
    rows = []
    for o in opts:
        for f in o["flags"]:
            rows.append("%s,@(%s, %s, %s)" % (ind, pq(f), ps_kind(o["value"]), pq(o["help"])))
    return rows


def ps_node(node, ind):
    """A hashtable literal for a command or subcommand."""
    I = "    "
    L = ["@{"]
    L.append(ind + I + "Help = %s" % pq(node["summary"]))
    if node.get("own_opts"):
        L.append(ind + I + "Own = $true   # its options only without a subcommand")
    if node["opts"]:
        L.append(ind + I + "Opts = @(")
        L.extend(ps_opts(node["opts"], ind + I * 2))
        L.append(ind + I + ")")
    else:
        L.append(ind + I + "Opts = @()")
    if node["args"]:
        L.append(ind + I + "Args = @(%s)" % ", ".join(ps_kind(a["kind"]) for a in node["args"]))
        L.append(ind + I + "Many = $%s" % ("true" if node["args"][-1]["many"] else "false"))
    else:
        L.append(ind + I + "Args = @()")
        L.append(ind + I + "Many = $false")
    if node["subs"]:
        L.append(ind + I + "Subs = [ordered]@{")
        for s in node["subs"]:
            sub = ps_node(s, ind + I * 2)
            L.append(ind + I * 2 + pq(s["name"]) + " = " + sub[0])
            L.extend(sub[1:])
        L.append(ind + I + "}")
    else:
        L.append(ind + I + "Subs = [ordered]@{}")
    L.append(ind + "}")
    return L


def gen_ps():
    L = []
    w = L.append
    I = "    "
    w("# PowerShell completion for lpc (LogicPacks)")
    w("# " + HEADER)
    w("# Load it in every session: add  . <path>\\lpc.ps1  to your $PROFILE. Works in Windows PowerShell 5.1 and PowerShell 7.")
    w("")
    w("Register-ArgumentCompleter -Native -CommandName @('lpc', 'lpc.exe') -ScriptBlock {")
    w(I + "param($wordToComplete, $commandAst, $cursorPosition)")
    w("")
    w(I + "$globalOpts = @(")
    L.extend(ps_opts(GLOBAL_OPTS, I * 2))
    w(I + ")")
    w(I + "$topOnly = @(")
    L.extend(ps_opts(TOP_ONLY_OPTS, I * 2))
    w(I + ")")
    w(I + "$commands = [ordered]@{")
    for c in COMMANDS:
        node = ps_node(c, I * 2)
        w(I * 2 + pq(c["name"]) + " = " + node[0])
        L.extend(node[1:])
    w(I + "}")
    w("")
    w(I + "function Get-LpcOptKind($opts, $flag) {")
    w(I * 2 + "foreach ($o in $opts) { if ($o[0] -ceq $flag) { return $o[1] } }")
    w(I * 2 + "return ''")
    w(I + "}")
    w(I + "function New-LpcResult($text, $tip, $type) {")
    w(I * 2 + "$shown = $text")
    w(I * 2 + "if ($text -match '[\\s''`$&(){};,|<>@#]') { $text = \"'\" + ($text -replace \"'\", \"''\") + \"'\" }")
    w(I * 2 + "if (-not $tip) { $tip = $shown }")
    w(I * 2 + "[System.Management.Automation.CompletionResult]::new($text, $shown, $type, $tip)")
    w(I + "}")
    w(I + "function Get-LpcValues($kind, $word) {")
    w(I * 2 + "if ($kind -like 'words:*') {")
    w(I * 3 + "foreach ($v in ($kind.Substring(6) -split ' ')) { if ($v -like \"$word*\") { New-LpcResult $v $v 'ParameterValue' } }")
    w(I * 3 + "return")
    w(I * 2 + "}")
    w(I * 2 + "if ($kind -ne 'dir' -and $kind -ne 'file') { return }")
    w(I * 2 + "$w = $word.Trim(\"'\", '\"')")
    w(I * 2 + "$cut = [Math]::Max($w.LastIndexOf('/'), $w.LastIndexOf('\\'))")
    w(I * 2 + "$prefix = if ($cut -ge 0) { $w.Substring(0, $cut + 1) } else { '' }")
    w(I * 2 + "$base = if ($prefix) { $prefix } else { '.' }")
    w(I * 2 + "if ($kind -eq 'dir') { $items = @(Get-ChildItem -LiteralPath $base -Directory -Force -ErrorAction SilentlyContinue) }")
    w(I * 2 + "else { $items = @(Get-ChildItem -LiteralPath $base -Force -ErrorAction SilentlyContinue) }")
    w(I * 2 + "$leaf = $w.Substring($cut + 1)")
    w(I * 2 + "foreach ($i in $items) {")
    w(I * 3 + "if ($i.Name -like \"$leaf*\") {")
    w(I * 4 + "$t = $prefix + $i.Name")
    w(I * 4 + "if ($i.PSIsContainer) { New-LpcResult $t $t 'ProviderContainer' } else { New-LpcResult $t $t 'ProviderItem' }")
    w(I * 3 + "}")
    w(I * 2 + "}")
    w(I + "}")
    w("")
    w(I + "# $dict.Keys reads the KEY named keys first (lpc keys): the dictionaries' own .Keys and .Count go through .PSBase")
    w(I + "# the words before the one being completed (lpc itself left out)")
    w(I + "$words = @($commandAst.CommandElements | Where-Object { $_.Extent.EndOffset -lt $cursorPosition -or")
    w(I * 2 + "($_.Extent.EndOffset -eq $cursorPosition -and $wordToComplete -eq '') } | ForEach-Object { $_.Extent.Text })")
    w(I + "if ($words.Count -gt 0) { $words = @($words | Select-Object -Skip 1) }")
    w(I + "$cmd = $null; $sub = $null; $npos = 0; $skip = $false; $prev = ''")
    w(I + "foreach ($w in $words) {")
    w(I * 2 + "$prev = $w")
    w(I * 2 + "if ($skip) { $skip = $false; $prev = ''; continue }")
    w(I * 2 + "if ($w -eq '--') { return }")
    w(I * 2 + "if ($w.StartsWith('-')) {")
    w(I * 3 + "$o = @()")
    w(I * 3 + "if ($cmd) { if (-not ($sub -and $commands[$cmd].Own)) { $o += $commands[$cmd].Opts }; if ($sub) { $o += $commands[$cmd].Subs[$sub].Opts } }")
    w(I * 3 + "if (Get-LpcOptKind $o $w) { $skip = $true }")
    w(I * 3 + "continue")
    w(I * 2 + "}")
    w(I * 2 + "if (-not $cmd) {")
    w(I * 3 + "if ($commands.Contains($w)) { $cmd = $w } else { $cmd = 'hub'; $npos = 1 }   # lpc DIR: the hub of DIR")
    w(I * 2 + "} elseif (-not $sub -and $commands[$cmd].Subs.PSBase.Count -gt 0 -and $commands[$cmd].Subs.Contains($w)) {")
    w(I * 3 + "$sub = $w")
    w(I * 2 + "} else { $npos++ }")
    w(I + "}")
    w("")
    w(I + "$opts = @() + $globalOpts")
    w(I + "if ($cmd) { if (-not ($sub -and $commands[$cmd].Own)) { $opts += $commands[$cmd].Opts }; if ($sub) { $opts += $commands[$cmd].Subs[$sub].Opts } } else { $opts += $topOnly }")
    w(I + "# the value of an option")
    w(I + "if ($skip -and $prev) {")
    w(I * 2 + "Get-LpcValues (Get-LpcOptKind $opts $prev) $wordToComplete")
    w(I * 2 + "return")
    w(I + "}")
    w(I + "if ($wordToComplete.StartsWith('-')) {")
    w(I * 2 + "foreach ($o in $opts) { if ($o[0] -like \"$wordToComplete*\") { New-LpcResult $o[0] $o[2] 'ParameterName' } }")
    w(I * 2 + "return")
    w(I + "}")
    w(I + "if (-not $cmd) {")
    w(I * 2 + "foreach ($k in $commands.PSBase.Keys) { if ($k -like \"$wordToComplete*\") { New-LpcResult $k $commands[$k].Help 'Command' } }")
    w(I * 2 + "Get-LpcValues 'dir' $wordToComplete")
    w(I * 2 + "return")
    w(I + "}")
    w(I + "$node = $commands[$cmd]")
    w(I + "if ($node.Subs.PSBase.Count -gt 0) {")
    w(I * 2 + "if ($sub) { $node = $node.Subs[$sub] }")
    w(I * 2 + "elseif ($npos -eq 0) {")
    w(I * 3 + "foreach ($k in $node.Subs.PSBase.Keys) { if ($k -like \"$wordToComplete*\") { New-LpcResult $k $node.Subs[$k].Help 'Command' } }")
    w(I * 3 + "if ($node.Args.Count -gt 0) { Get-LpcValues $node.Args[0] $wordToComplete }   # lpc gpu RTX4090")
    w(I * 3 + "return")
    w(I * 2 + "} else { return }")
    w(I + "}")
    w(I + "$n = $node.Args.Count")
    w(I + "if ($n -eq 0) { return }")
    w(I + "$kind = if ($npos -lt $n) { $node.Args[$npos] } elseif ($node.Many) { $node.Args[$n - 1] } else { '' }")
    w(I + "Get-LpcValues $kind $wordToComplete")
    w("}")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------------------------------------ man page
def roff(s):
    """Escape text for roff: backslashes, hyphens (as \\-), and a leading dot or quote."""
    s = s.replace("\\", "\\e").replace("-", "\\-")
    if s[:1] in (".", "'"):
        s = "\\&" + s
    return s


def roff_flags(o):
    f = ", ".join("\\fB%s\\fR" % roff(x) for x in o["flags"])
    if o["value"] is not None:
        f += " \\fI%s\\fR" % roff(o["metavar"])
    return f


def roff_usage(c, parent=None):
    parts = ["\\fBlpc\\fR"]
    if parent:
        parts.append("\\fB%s\\fR" % roff(parent["name"]))
    parts.append("\\fB%s\\fR" % roff(c["name"]))
    if c["subs"] and c["args"]:
        parts.append("[\\fI%s\\fR | %s]" % (roff(c["args"][0]["name"]),
                                           "|".join("\\fB%s\\fR" % roff(s["name"]) for s in c["subs"])))
        return " ".join(parts)
    if c["subs"]:
        parts.append("|".join("\\fB%s\\fR" % roff(s["name"]) for s in c["subs"]))
    for a in c["args"]:
        t = "\\fI%s\\fR%s" % (roff(a["name"]), "..." if a["many"] else "")
        parts.append("[%s]" % t if a["optional"] else t)
    return " ".join(parts)


def gen_man():
    L = []
    w = L.append
    w(".\\\" " + HEADER)
    w(".TH LPC 1 \"%s\" \"LogicPacks\" \"User Commands\"" % MAN_DATE)
    w(".SH NAME")
    w("lpc \\- " + roff(NAME_LINE))
    w(".SH SYNOPSIS")
    w(".B lpc")
    w("[\\fIDIR\\fR] [\\fIOPTIONS\\fR]")
    w(".br")
    w(".B lpc")
    w("\\fICOMMAND\\fR [\\fIARGUMENTS\\fR] [\\fIOPTIONS\\fR]")
    w(".SH DESCRIPTION")
    w(roff("lpc runs LogicPacks on your own computer and works like code . in any folder: the LogicPacks page "
           "(coding workspace, Creative Studio, terminal, Jupyter, Python and an agent) opens for the folder in your browser, "
           "served on 127.0.0.1. A second lpc in the same folder reuses the running server."))
    w(".PP")
    w(roff("AI works with your own provider keys or local models. After lpc login, LogicPacks credits and the vault keys "
           "of your account (as placeholders, never printed) light up by themselves while the LogicPacks API answers; "
           "when it does not, lpc says so plainly and your own keys keep working."))
    w(".PP")
    w(roff("Every command is agent friendly: --json prints one JSON object on stdout, lpc never prompts without a terminal, "
           "and the exit codes below are stable. lpc agent-help prints the whole reference for coding agents."))
    w(".SH COMMANDS")
    for c in COMMANDS:
        w(".TP")
        w(roff_usage(c))
        w(roff(c["summary"]) + ".")
        if c["more"]:
            w(roff(c["more"]))
        if c["opts"] or c["subs"] or c["args"]:
            w(".RS")
            for a in c["args"]:
                w(".TP")
                w("\\fI%s\\fR" % roff(a["name"]))
                w(roff(a["help"]) if isinstance(a["kind"], str) else
                  roff(a["help"]) + "; one of " + roff(", ".join(a["kind"])))
            for o in c["opts"]:
                w(".TP")
                w(roff_flags(o))
                w(roff(o["help"]) + ("" if not isinstance(o["value"], tuple) else ": " + roff(" | ".join(o["value"]))))
            for s in c["subs"]:
                w(".TP")
                w(roff_usage(s, c))
                w(roff(s["summary"]) + ".")
                if s["opts"] or s["args"]:
                    w(".RS")
                    for a in s["args"]:
                        w(".TP")
                        w("\\fI%s\\fR" % roff(a["name"]))
                        w(roff(a["help"]))
                    for o in s["opts"]:
                        w(".TP")
                        w(roff_flags(o))
                        w(roff(o["help"]) + ("" if not isinstance(o["value"], tuple) else ": " + roff(" | ".join(o["value"]))))
                    w(".RE")
            w(".RE")
    w(".SH OPTIONS")
    w(roff("These work with every command:"))
    for o in GLOBAL_OPTS + TOP_ONLY_OPTS:
        w(".TP")
        w(roff_flags(o))
        w(roff(o["help"]) + ".")
    w(".SH EXIT STATUS")
    for code, meaning in EXIT_CODES:
        w(".TP")
        w("\\fB%d\\fR" % code)
        w(roff(meaning) + ".")
    w(".PP")
    w(roff('With --json an error is {"ok": false, "error": {"code", "message", "hint"}, "exit_code": N, "command": NAME}.'))
    w(".SH ENVIRONMENT")
    for name, meaning in ENVIRONMENT:
        w(".TP")
        w("\\fB%s\\fR" % roff(name))
        w(roff(meaning) + ".")
    w(".SH FILES")
    for name, meaning in FILES:
        w(".TP")
        w("\\fI%s\\fR" % roff(name))
        w(roff(meaning) + ".")
    w(".SH EXAMPLES")
    for line, meaning in EXAMPLES:
        w(".TP")
        w("\\fB%s\\fR" % roff(line))
        w(roff(meaning) + ".")
    w(".SH SEE ALSO")
    w("\\fBlp\\fR(1), \\fBgit\\fR(1), \\fBgh\\fR(1), \\fBwrangler\\fR(1), \\fBcloudflared\\fR(1)")
    w(".PP")
    w(roff("https://logicpacks.io/docs and https://logicpacks.io/llms.txt"))
    return "\n".join(wrap_roff(L)) + "\n"


def wrap_roff(lines, width=79):
    """Fill text lines to `width` (requests and comments stay as they are); a piece that would start with . or ' gets \\&."""
    import textwrap
    out = []
    for line in lines:
        if line.startswith(".") or len(line) <= width:
            out.append(line)
            continue
        for piece in textwrap.wrap(line, width, break_long_words=False, break_on_hyphens=False):
            out.append("\\&" + piece if piece[:1] in (".", "'") else piece)
    return out


GENERATORS = {"bash": gen_bash, "zsh": gen_zsh, "fish": gen_fish, "powershell": gen_ps, "man": gen_man}


def render():
    """{relative path: text} for every output."""
    check_table()
    return {OUTPUTS[k]: GENERATORS[k]() for k in OUTPUTS}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root = ROOT
    if "--root" in argv:
        root = os.path.abspath(argv[argv.index("--root") + 1])
    check = "--check" in argv
    bad = []
    for rel, text in render().items():
        path = os.path.join(root, rel)
        data = text.encode("utf-8")
        if check:
            try:
                with open(path, "rb") as f:
                    same = f.read() == data
            except OSError:
                same = False
            if not same:
                bad.append(rel)
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        print("wrote " + rel)
    if bad:
        sys.stderr.write("out of date (run python3 install/distros/completions/gen.py): %s\n" % ", ".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
