"""`lpc mail`: the Email workspace (the native `lpmail` binary). Accounts live in ~/.logicpacks/mail; passwords and
OAuth tokens only in the LogicPacks vault (through lp/lpc/mailvault.py, never printed).

  lpc mail [DIR]                      open the Mail page (one per computer; a running one is reused)
  lpc mail add [--preset gmail|outlook|icloud|fastmail|zoho|yahoo|custom] [--email E] [--password-stdin]
               [--imap HOST[:PORT[:tls|starttls|none]]] [--smtp HOST[:PORT[:SEC]]] [--login NAME] [--name NAME]
  lpc mail add --oauth google|microsoft [--email E] [--device]
  lpc mail accounts | folders | drafts | presets | tools
  lpc mail remove ACCOUNT             forget an account on this computer (the mailbox is not touched)
  lpc mail ls [--folder F] [--page N] [--size N]
  lpc mail read UID [--folder F] [--mark-read]
  lpc mail search QUERY [--folder F] [--local]
  lpc mail save UID N [--out FILE]    save attachment N of a message
  lpc mail summarise [--query Q | --uids 1,2] [--limit N]
  lpc mail send --to A [--cc A] [--bcc A] --subject S (--text T | --text-file F|-) [--attach FILE]...
                [--reply-to UID [--reply-all]] [--forward UID] [--folder F] [--dry-run]
  lpc mail draft (same fields as send)   a draft for the Mail page's confirm card; never sends
                [--with-secrets FILE]   (send/draft, a person on a terminal only) mail this one key-looking file anyway
  lpc mail pick FILE                  (a person, on a terminal) let the AI agent attach FILE from outside the workspace
  lpc mail picks                      files picked for the agent (pick token, name, size)
Every command takes --account EMAIL|ID (default: the first account).

Sending: on a terminal lpc shows the message and asks. Without a terminal (agents, scripts) a send needs --yes AND a
--dry-run of the exact same message first (within 30 minutes): `lpc mail send ... --dry-run`, check, then
`lpc mail send ... --yes`. The AI agent never sends: it drafts, and a person presses Send on the Mail page.

Attachments in a draft made without a terminal (or with --json): only files in the mail workspace folder
(~/.logicpacks/mail) or a file a person picked with `lpc mail pick FILE` (asks on a terminal; good for 12 hours).
Keys and sign-ins (~/.ssh, ~/.aws, .env files, the LogicPacks home, ...) are never attached. A refusal exits 13
(forbidden). On the Mail page the person attaches files directly with the file picker.
An AI agent's attachment also needs a person's yes: exit 5 with a code; the person runs `lpc approve CODE` (or
clicks on the Mail page). `--approval-token T` / LPC_APPROVAL_TOKEN: a token from `lpc approvals token` (one folder).

`lpc mail save` never writes into a key or sign-in folder (~/.ssh, ...), the LogicPacks home (except mail/ and spaces/),
a shell startup file, autostart / LaunchAgents / systemd / cron, a git hook, a system folder or a folder on PATH, over an
executable, or through a symlink. Exit 13 (forbidden).

Keys and sign-ins are never mailed by any command (send, dry run, draft, reply, forward; --attach and --text-file):
~/.ssh, ~/.aws, ~/.gnupg, ~/.kube, ~/.config/gcloud, ~/.docker/config.json, ~/.netrc, ~/.pypirc, .env files, *.pem, *.key,
*.p12, *.pfx, id_* key files, the LogicPacks home (except mail/ and spaces/), links to them, and any file that holds a
private key or a live-looking token. Exit 13 (forbidden); nothing is read by lpmail. A person at a terminal can name one
such file with --with-secrets FILE (asks for a typed yes; never with --json, --no-input or without a terminal).
"""
import json
import os
import subprocess
import sys

from . import out

PASS_GLOBALS = ()
FIELDS = ("--to", "--cc", "--bcc", "--subject", "--text", "--text-file", "--attach", "--folder", "--account")

SPEC = {
    "summary": "the Email workspace: sign in with IMAP/SMTP (app password) or OAuth, read, search, reply, send with a confirm",
    "usage": "lpc mail [DIR] | lpc mail add|accounts|remove|folders|ls|read|search|save|summarise|send|draft|drafts|pick|picks ...",
    "args": [{"name": "DIR", "help": "any folder (Mail is one page per computer)", "default": "."}],
    "options": [
        {"flag": "--account EMAIL|ID", "help": "which account (default: the first)"},
        {"flag": "--folder F", "help": "mail folder (default INBOX)"},
        {"flag": "--dry-run", "help": "send: show what would be sent and remember it; needed before a non-interactive --yes send"},
        {"flag": "--password-stdin", "help": "add: read the app password from stdin"},
        {"flag": "--with-secrets FILE", "help": "send/draft: a person at a terminal mails this one key-looking file anyway (typed yes; never with --json)"},
        {"flag": "--oauth google|microsoft", "help": "add: browser sign-in (needs LPMAIL_GOOGLE_CLIENT_ID / LPMAIL_MS_CLIENT_ID)"},
    ],
    "subcommands": {
        "add": "add an account (app password checked against both servers, then kept in the vault)",
        "accounts": "accounts on this computer (no secrets)",
        "remove": "forget an account and its cache here (asks)",
        "folders": "folders of an account",
        "ls": "a page of a folder, newest first",
        "read": "one message: headers, text, attachment list",
        "search": "server-side IMAP search (or --local: the cache)",
        "save": "save an attachment to a file",
        "summarise": "a digest of messages for an AI to summarise",
        "send": "send (asks on a TTY; else --dry-run first, then --yes)",
        "draft": "save a draft that shows as a confirm card on the Mail page",
        "drafts": "drafts waiting for a confirm",
        "pick": "a person lets the agent attach one file from outside the workspace (terminal only; asks)",
        "picks": "files picked for the agent: pick token, name, size",
        "tools": "the agent tool list (JSON schemas)",
        "presets": "the mail providers `lpc mail add --preset` knows",
    },
    "json": {"url": "one-time link to the Mail page (lpc mail [DIR])", "port": "127.0.0.1 port", "pid": "lpmail process id",
             "reused": "true when the running Mail server was reused", "ms": "milliseconds until ready", "opened": "browser opened"},
    "subcommand_json": {"ls": "folder, items: [{uid, from, from_name, subject, date, seen, att}], total, page, size, pages",
                        "search": "folder, query, items (newest 50), total, source: server; --local: query, items (newest 100), source: cache",
                        "read": "uid, from, to, cc, subject, date, text, attachments [{n, name, type, size}]",
                        "send --dry-run": "preview: {to, cc, bcc, subject, text, recipients, attachments, hash}, sent: false",
                        "send": "sent: true, result: {recipients, bytes, saved_to}", "draft": "draft_id, sent: false, draft.attachment_files [{name, from, size}]",
                        "pick": "pick, name, size, path, expires", "picks": "picks: [{pick, name, size, path, expires}]"},
    "exits": ["ok", "error", "usage", "needs_confirm", "not_found", "missing_dependency", "network", "timeout", "conflict", "forbidden"],
    "prompts": "send: the message and 'Send?'; remove: 'Forget this account?'; pick: 'Let the AI agent attach FILE?' (no --yes: a person must answer)",
    "destructive": True,
    "example": "lpc mail send --to a@b.c --subject Hi --text Hello --dry-run --json",
}


def _bin():
    p = os.environ.get("LPMAIL_BIN")
    if p:
        return p
    from . import binaries
    try:
        return binaries.resolve("lpmail")
    except binaries.BinError as e:
        raise out.Fail("missing_dependency", str(e), hint="lpc update")


def _env():
    from . import paths
    env = dict(os.environ)
    env.setdefault("LPMAIL_HOME", paths.sub("mail"))
    env.setdefault("LPMAIL_VAULT_CMD", json.dumps([sys.executable, "-m", "lp.lpc.mailvault"]))
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def call(args, stdin=None, tty=False):
    """Run `lpmail cli ARGS`; the parsed JSON on success, out.Fail with lpmail's error code otherwise."""
    kw = {"stdout": subprocess.PIPE, "env": _env()}
    if stdin is not None:
        kw["input"] = stdin.encode()
    elif not tty:
        kw["stdin"] = subprocess.DEVNULL
    try:
        r = subprocess.run([_bin(), "cli"] + list(args), **kw)
    except OSError as e:
        raise out.Fail("missing_dependency", "cannot run lpmail: %s" % e, hint="lpc update")
    try:
        d = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise out.Fail("error", "lpmail gave no answer (exit %d)" % r.returncode)
    if not d.get("ok"):
        e = d.get("error") or {}
        code = e.get("code") if e.get("code") in out.CODE else "error"
        hint = {"needs_confirm": "lpc mail send ... --dry-run, check it, then the same with --yes",
                "not_found": "lpc mail accounts / lpc mail ls"}.get(code)
        extra = {k: d[k] for k in ("needs_confirm", "code", "expires", "approve") if k in d}   # M19: lpmail's own approvals gate
        if extra.get("code"):
            hint = "lpc approve %s (a person, in a terminal) or the Mail page" % extra["code"]
        raise out.Fail(code, e.get("message") or "failed", hint=hint, **extra)
    d.pop("ok", None)
    return d


# ---------------------------------------------------------------- open the page
def _serve(b, folder, port, state):
    return [b, "serve", "--port", str(port), "--root", folder, "--state", state, "--host", "127.0.0.1"]


def _pair(b, state):
    return [b, "pair", "--state", state, "--label", "owner", "--ttl", "300"]


def register():
    from . import servers
    if "mail" not in servers.KINDS:
        servers.register_kind(servers.Kind("mail", "lpmail", _serve, _pair, "http://127.0.0.1:{port}/pair#token={token}"))


def open_page(argv):
    """The Mail page (one server per computer, keyed on the mail folder), opened with a fresh pair link."""
    from . import folder as fo, paths
    for a in argv:
        if a.startswith("-") and a not in ("--no-open", "--json"):
            raise out.Fail("usage", "unknown option %s" % out.shown_arg(a), hint="lpc mail --help")
    if os.environ.get("LPMAIL_BIN"):
        os.environ.setdefault("LPC_BIN_DIR", os.path.dirname(os.environ["LPMAIL_BIN"]))
    for k, v in _env().items():          # lpmail serve inherits these (vault bridge, data folder)
        if k.startswith("LPMAIL_") or k == "PYTHONPATH":
            os.environ[k] = v
    register()
    rest = [a for a in argv if a.startswith("-")]
    return fo.open_folder("mail", [paths.sub("mail")] + rest, label="mail")


# ---------------------------------------------------------------- helpers
def _take(argv, flag, has_value=True):
    """Remove `flag` (and its value) from argv; returns the value(s) list."""
    vals, rest, i = [], [], 0
    while i < len(argv):
        if argv[i] == flag:
            if has_value:
                if i + 1 >= len(argv):
                    raise out.Fail("usage", "%s needs a value" % flag)
                vals.append(argv[i + 1])
                i += 2
                continue
            vals.append(True)
            i += 1
            continue
        rest.append(argv[i])
        i += 1
    argv[:] = rest
    return vals


def _one(argv, flag):
    v = _take(argv, flag)
    return v[-1] if v else None


def _fields(argv, files=None):
    """The message flags for lpmail (validated: nothing unknown left). `files` gets every local file the message would
    carry (--attach, --text-file), for mailguard."""
    args = []
    for f in FIELDS:
        for v in _take(argv, f):
            local = f == "--attach" or (f == "--text-file" and v != "-")
            args += [f, os.path.abspath(v) if local else v]
            if local and files is not None:
                files.append(os.path.abspath(v))
    for f, to in (("--reply-to", "--reply-to-uid"), ("--forward", "--forward-uid")):
        v = _one(argv, f)
        if v is not None:
            if not v.isdigit():
                raise out.Fail("usage", "%s takes a message UID" % f)
            args += [to, v]
    if _take(argv, "--reply-all", False):
        args.append("--reply-all")
    return args


def _vals(args, flag):
    return [args[i + 1] for i in range(len(args) - 1) if args[i] == flag]


def _no_rest(argv, cmd):
    if argv:
        raise out.Fail("usage", "unknown argument %s" % argv[0], hint="lpc mail --help (%s)" % cmd)


def _when(ts):
    import time
    if not ts:
        return ""
    t = time.localtime(ts)
    return time.strftime("%H:%M" if time.strftime("%Y%m%d", t) == time.strftime("%Y%m%d") else "%b %d", t)


def _rows(d):
    lines = []
    for m in d.get("items") or []:
        lines.append("%s %6s  %-6s  %-24.24s  %s%s" % ("*" if not m.get("seen", True) else " ", m.get("uid"), _when(m.get("date")),
                                                     m.get("from_name") or m.get("from") or "", "[att] " if m.get("att") else "",
                                                     m.get("subject") or "(no subject)"))
    if not lines:
        return "no messages"
    head = ""
    if "total" in d and "page" in d:
        head = "%s: page %d of %d (%d messages)\n" % (d.get("folder"), d.get("page", 0) + 1, max(1, d.get("pages") or 1), d.get("total") or 0)
    return head + "\n".join(lines)


def _addr(a):
    return ("%s <%s>" % (a.get("name"), a.get("email"))) if a.get("name") else (a.get("email") or "")


def _msg(d):
    s = ["From: " + _addr(d.get("from") or {}), "To: " + ", ".join(_addr(x) for x in d.get("to") or [])]
    if d.get("cc"):
        s.append("Cc: " + ", ".join(_addr(x) for x in d["cc"]))
    s += ["Subject: " + (d.get("subject") or ""), "UID: %s  Folder: %s" % (d.get("uid"), d.get("folder"))]
    for a in d.get("attachments") or []:
        s.append("Attachment %d: %s (%s, %d bytes)" % (a["n"], a["name"], a["type"], a["size"]))
    return "\n".join(s) + "\n\n" + (d.get("text") or "")


def _preview(p):
    s = ["From:    %s" % p.get("from"), "To:      %s" % p.get("to")]
    for k in ("cc", "bcc"):
        if p.get(k):
            s.append("%-8s %s" % (k.capitalize() + ":", p[k]))
    s.append("Subject: %s" % p.get("subject"))
    for a in p.get("attachments") or []:
        s.append("Attach:  %s (%d bytes)" % (a.get("name"), a.get("size") or 0))
    s.append("-" * 60)
    s.append(p.get("text") or "")
    s.append("-" * 60)
    return "\n".join(s)


# ---------------------------------------------------------------- commands
def _send(argv, draft=False):
    from . import mailguard
    dry = bool(_take(argv, "--dry-run", False))
    with_secrets = [os.path.abspath(v) for v in _take(argv, "--with-secrets")]
    token = _one(argv, "--approval-token")     # M19: a standing token (also $LPC_APPROVAL_TOKEN)
    files = []
    args = _fields(argv, files)
    _no_rest(argv, "send")
    agent = draft and not out.interactive()
    from . import approvals
    if with_secrets and approvals.agent_markers():
        raise out.Fail("forbidden", "--with-secrets is only honoured for a person at a terminal, not under an AI agent (%s)"
                       % approvals.agent_markers()[0], hint="run the command yourself in a terminal")
    # keys and sign-ins never reach lpmail (exit 13); only a person at a terminal may let one exact file through
    allow = mailguard.guard(files, with_secrets, agent=agent)
    args += sum((["--allow-secret", p] for p in allow), [])
    tty = bool(allow)                      # lpmail honours --allow-secret only with the terminal on its stdin
    attach = [v for i, v in enumerate(args) if i and args[i - 1] == "--attach"]
    if attach and not dry:
        # M19: an AI agent's attachment needs a person's yes first (after the hard blocks above, which nothing passes)
        if approvals.is_person():
            tty = True                     # lpmail (0.1.2+) sees the person's terminal and asks nothing more
        else:
            present = [p for p in attach if os.path.isfile(p)]
            act = approvals.mail_action(present, to=_vals(args, "--to"), cc=_vals(args, "--cc"), bcc=_vals(args, "--bcc"),
                                        account=_vals(args, "--account")[-1] if _vals(args, "--account") else "")
            got = approvals.require("mail.attach", act, token=token)
            if got.get("code"):
                args += ["--approval-grant", got["code"]]
    if draft:
        # without a person at the terminal (agents, scripts, --json) the attach policy applies: workspace or picked files only
        d = call(["draft"] + args + (["--agent"] if agent else []), tty=tty)
        out.emit(d, human=lambda d: "draft %s saved; open the Mail page (lpc mail) to check it and send" % d["draft_id"])
        return 0
    if dry:
        d = call(["dryrun"] + args, tty=tty)
        out.emit(d, human=lambda d: _preview(d["preview"]) + "\n(dry run: nothing sent; the same command with --yes sends it)")
        return 0
    if out.yes():
        d = call(["send"] + args, tty=tty)    # lpmail checks the earlier dry run of this exact message
    elif out.interactive():
        p = call(["preview"] + args, tty=tty)["preview"]
        out.say(_preview(p))
        if not out.confirm("Send this to %d recipient(s)?" % len(p.get("recipients") or [])):
            out.emit({"sent": False}, human=lambda d: "not sent")
            return 0
        d = call(["send", "--after-prompt"] + args, tty=True)
    else:
        raise out.Fail("needs_confirm", "sending without a terminal needs a dry run, then --yes",
                       hint="lpc mail send ... --dry-run, check it, then the same command with --yes")
    out.emit(d, human=lambda d: "sent to %s" % ", ".join(d["result"]["recipients"]))
    return 0


def _pick(argv):
    """A person lets the agent attach one file from outside the workspace. Needs a terminal and a typed yes: an agent
    cannot answer it (--yes does not count here)."""
    if len(argv) != 1 or argv[0].startswith("-"):
        raise out.Fail("usage", "lpc mail pick FILE")
    path = os.path.abspath(argv[0])
    if not out.interactive():
        raise out.Fail("needs_confirm", "picking a file for the AI agent needs a person at a terminal",
                       hint="run `lpc mail pick FILE` yourself in a terminal (no --json / --no-input)")
    sys.stderr.write("Let the AI agent attach %s to drafts for the next 12 hours? [y/N] " % path)
    sys.stderr.flush()
    if (sys.stdin.readline() or "").strip().lower() not in ("y", "yes"):
        out.emit({"picked": False}, human=lambda d: "not picked")
        return 0
    d = call(["pick", "--path", path, "--after-prompt"], tty=True)
    out.emit(d, human=lambda d: "picked %s (%d bytes): the agent can attach it by pick token %s" % (d["path"], d["size"], d["pick"]))
    return 0


def _parse_server(s, default_port):
    parts = s.split(":")
    host = parts[0]
    port = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else default_port
    sec = parts[2] if len(parts) > 2 else ""
    return {"host": host, "port": port, "security": sec}


def _add(argv):
    prov = _one(argv, "--oauth")
    email = _one(argv, "--email")
    if prov:
        args = ["oauth", "--provider", prov] + (["--email", email] if email else [])
        if _take(argv, "--device", False):
            args.append("--device")
        _no_rest(argv, "add")
        d = call(args, tty=True)
        out.emit(d, human=lambda d: "added %s" % d["account"]["email"])
        return 0
    v = {"preset": _one(argv, "--preset") or "", "login": _one(argv, "--login") or "", "name": _one(argv, "--name") or ""}
    imap, smtp = _one(argv, "--imap"), _one(argv, "--smtp")
    if imap:
        v["imap"] = _parse_server(imap, 993)
    if smtp:
        v["smtp"] = _parse_server(smtp, 465)
    from_stdin = bool(_take(argv, "--password-stdin", False))
    _no_rest(argv, "add")
    v["email"] = email or out.ask("Email address:", flag="--email")
    if from_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
    elif out.interactive():
        import getpass
        pw = getpass.getpass("App password for %s (not shown): " % v["email"])
    else:
        raise out.Fail("needs_confirm", "needs the app password", hint="pipe it in with --password-stdin")
    v["password"] = pw
    d = call(["add"], stdin=json.dumps(v))
    out.emit(d, human=lambda d: "added %s (%s)" % (d["account"]["email"], d["account"]["imap"]["host"]))
    return 0


def run(argv):
    argv = list(argv)
    if argv[:1] in (["-h"], ["--help"], ["help"]) or "-h" in argv or "--help" in argv:   # `lpc mail ls --help` too
        out.emit({"help": __doc__.strip()}, human=lambda d: d["help"])
        return 0
    if not argv or argv[0] in ("open", ".") or os.path.isdir(argv[0]) or argv[0].startswith("-"):
        rest = argv[1:] if argv and (argv[0] == "open" or argv[0] == "." or os.path.isdir(argv[0])) else argv
        return open_page(rest)
    sub, argv = argv[0], argv[1:]
    acct = []
    a = _one(argv, "--account")
    if a:
        acct = ["--account", a]
    if sub in ("send", "draft"):
        if a:
            argv += ["--account", a]
        return _send(argv, draft=(sub == "draft"))
    if sub == "add":
        return _add(argv)
    if sub == "pick":
        return _pick(argv)
    if sub in ("accounts", "presets", "drafts", "tools", "folders", "picks"):
        _no_rest(argv, sub)
        d = call([sub] + (acct if sub == "folders" else []))
        human = {
            "accounts": lambda d: "\n".join("%s  (%s, %s)" % (x["email"], x["preset"], x["auth"]) for x in d["accounts"]) or "no accounts: lpc mail add",
            "folders": lambda d: "\n".join(f["name"] + ("  [%s]" % f["special"] if f.get("special") else "") for f in d["folders"]),
            "picks": lambda d: "\n".join("%s  %s  (%d bytes)" % (x["pick"], x["path"], x["size"]) for x in d["picks"]) or "no picked files",
            "drafts": lambda d: "\n".join("%s  %s  to %s%s" % (x["id"], x["subject"] or "(no subject)", x["to"], "  (agent)" if x.get("source") == "agent" else "") for x in d["drafts"]) or "no drafts",
        }.get(sub)
        out.emit(d, human=human)
        return 0
    if sub == "remove":
        if len(argv) != 1 or argv[0].startswith("-"):     # `remove --all` is a typo'd option, not an account named "--all"
            raise out.Fail("usage", "lpc mail remove ACCOUNT" if len(argv) != 1 else "unknown option %s" % out.shown_arg(argv[0]),
                           hint="lpc mail remove ACCOUNT (lpc mail accounts lists them)")
        if not out.confirm("Forget %s on this computer (saved sign-in and cache; the mailbox is not touched)?" % argv[0]):
            return 0
        out.emit(call(["remove", "--account", argv[0]]), human=lambda d: "removed")
        return 0
    if sub == "ls":
        args = ["ls"] + acct
        for f in ("--folder", "--page", "--size"):
            v = _one(argv, f)
            if v is not None:
                args += [f, v]
        _no_rest(argv, "ls")
        out.emit(call(args), human=_rows)
        return 0
    if sub == "read":
        mark = bool(_take(argv, "--mark-read", False))
        fol = _one(argv, "--folder")
        if len(argv) != 1 or not argv[0].isdigit():
            raise out.Fail("usage", "lpc mail read UID [--folder F]")
        args = ["read", "--uid", argv[0]] + acct + (["--folder", fol] if fol else []) + (["--mark-read"] if mark else [])
        out.emit(call(args), human=_msg)
        return 0
    if sub == "search":
        local = bool(_take(argv, "--local", False))
        fol = _one(argv, "--folder")
        if not argv:
            raise out.Fail("usage", "lpc mail search QUERY")
        args = ["search", "--query", " ".join(argv)] + acct + (["--folder", fol] if fol else []) + (["--local"] if local else [])
        out.emit(call(args), human=_rows)
        return 0
    if sub == "save":
        o, fol = _one(argv, "--out"), _one(argv, "--folder")
        force = bool(_take(argv, "--force", False))
        if len(argv) != 2 or not all(x.isdigit() for x in argv):
            raise out.Fail("usage", "lpc mail save UID N [--out FILE]")
        args = ["save-attachment", "--uid", argv[0], "--n", argv[1]] + acct + (["--folder", fol] if fol else [])
        if not o:
            # lpmail would name the file after the attachment (the sender chose it): look the name up and check that path
            m = call(["read", "--uid", argv[0]] + acct + (["--folder", fol] if fol else []))
            a = [x for x in m.get("attachments") or [] if str(x.get("n")) == argv[1]]
            if not a:
                raise out.Fail("not_found", "message %s has no attachment %s" % (argv[0], argv[1]), hint="lpc mail read %s" % argv[0])
            o = (a[0].get("name") or "attachment").replace("/", "_").replace("\\", "_")
        from . import mailguard
        # never into ~/.ssh, a shell startup file, autostart, a git hook, PATH, a link ...: exit 13 (lpmail is not run)
        dest = mailguard.guard_save(o)
        args += ["--out", dest] + (["--force"] if force else [])
        out.emit(call(args), human=lambda d: "saved %s (%d bytes)" % (d["saved"], d["size"]))
        return 0
    if sub in ("summarise", "summarize"):
        args = ["summarise"] + acct
        for f in ("--folder", "--query", "--uids", "--limit"):
            v = _one(argv, f)
            if v is not None:
                args += [f, v]
        _no_rest(argv, sub)
        out.emit(call(args), human=lambda d: "\n\n".join("#%s %s | %s\n%s" % (m["uid"], _addr(m.get("from") or {}), m["subject"], m["text"][:400]) for m in d["messages"]))
        return 0
    raise out.Fail("usage", "unknown mail command %s" % sub, hint="lpc mail --help")
