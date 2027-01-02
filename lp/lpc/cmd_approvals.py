"""`lpc approvals`: what AI agents may do without asking, and what they asked for.

  lpc approvals pending                  codes waiting for a person (lpc approve CODE)
  lpc approvals ls                       standing tokens (never shown in full) and "allow all" session grants
  lpc approvals token --scope mail.attach --folder DIR [--expires 2h]
                                         (a person, at a terminal) a token an agent can use for unattended runs: files
                                         in DIR only, until it expires. Shown once. Give it to the agent as
                                         LPC_APPROVAL_TOKEN (or --approval-token).
  lpc approvals revoke ID|all            stop a token now (ID from `lpc approvals ls`)
  lpc approvals end SESSION              end an "allow all" session grant now
  lpc approvals log [--limit N]          the audit log of approvals (every use is logged)

Keys, the vault, .env and key files, browser profiles and everything `lpc mail` refuses stay refused with any token or
"allow all". Scopes: mail.attach (more later: deploy, push, delete, GPU rent over a price).
Limit: programs that run as you on your own computer can read these files too; approvals stop an agent that works
through lpc and its tools, they are not a sandbox.
"""
import json
import os
import time

from . import out

SPEC = {
    "summary": "approvals: codes, tokens, log",
    "usage": "lpc approvals pending|ls|token|revoke|log",
    "args": [],
    "options": [],
    "subcommands": {"pending": "codes waiting", "ls": "tokens (never in full), allow-all sessions", "token": "make a token (a person)",
                    "revoke": "stop a token", "end": "end an allow-all", "log": "audit log"},
    "json": {},
    "exits": ["ok", "usage", "not_found", "forbidden"],
    "prompts": None,              # token: a person's typed answer on the terminal; never --yes, never an agent
    "destructive": False,
    "example": "lpc approvals ls --json",
}


def _when(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _take(argv, flag):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 >= len(argv):
            raise out.Fail("usage", "%s needs a value" % flag)
        v = argv[i + 1]
        del argv[i:i + 2]
        return v
    return None


def _rest(argv):
    if argv:
        raise out.Fail("usage", "unknown argument %s" % out.shown_arg(argv[0]), hint="lpc approvals --help")


def run(argv):
    from . import approvals
    argv = list(argv)
    if not argv or argv[0] == "help" or any(a in ("-h", "--help") for a in argv):
        out.emit({"help": __doc__.strip()}, human=lambda d: d["help"])
        return 0
    sub, argv = argv[0], argv[1:]
    if sub == "pending":
        _rest(argv)
        ps = [{"code": approvals.show_code(p["code"]), "scope": p["scope"], "summary": p["summary"], "expires": p["expires"]}
              for p in approvals.pending()]
        out.emit({"pending": ps}, human=lambda d: "\n".join(
            "%s  %s  %s  (%s)" % (p["code"], p["scope"], ", ".join(f["path"] for f in p["summary"].get("files") or []),
                                  p["summary"].get("agent")) for p in d["pending"]) or "nothing waiting")
        return 0
    if sub == "ls":
        _rest(argv)
        now = time.time()
        ts = [{"id": t["id"], "scope": t["scope"], "folder": t["folder"], "created": t["created"], "expires": t["expires"],
               "by": t.get("by"), "revoked": bool(t.get("revoked")), "expired": t["expires"] <= now,
               "tampered": bool(t.get("tampered")), "shown": approvals.shown(t)} for t in approvals.tokens(include_bad=True)]
        ss = approvals.session_grants()

        def human(d):
            L = ["%s  %s  %s  until %s%s" % (t["shown"], t["scope"], t["folder"], _when(t["expires"]),
                                             "  REVOKED" if t["revoked"] else "  expired" if t["expired"] else
                                             "  TAMPERED (not honoured)" if t["tampered"] else "") for t in d["tokens"]]
            L += ["allow-all %s  %s  until %s" % (s["sid"], s["scope"], _when(s["expires"])) for s in d["sessions"]]
            return "\n".join(L) or "no tokens, no allow-all sessions"
        out.emit({"tokens": ts, "sessions": ss}, human=human)
        return 0
    if sub == "token":
        scope, folder, exp = _take(argv, "--scope"), _take(argv, "--folder"), _take(argv, "--expires")
        _rest(argv)
        if not scope or not folder:
            raise out.Fail("usage", "lpc approvals token --scope mail.attach --folder DIR [--expires 2h]")
        secs = approvals.parse_duration(exp) if exp else approvals.TOKEN_DEFAULT
        why = approvals.approver_problem({})
        if why:
            approvals.audit("approval.refused_approver", scope=scope, reason="token: " + why)
            raise out.Fail("forbidden", "no token made: %s" % why, hint="a person runs this in their own terminal")
        real = os.path.realpath(os.path.abspath(os.path.expanduser(folder)))
        out.warn("A token lets an AI agent do %s with files under %s for %d min, without asking. Keys and .env files stay "
                 "refused." % (scope, real, secs // 60))
        if approvals.read_tty("Make this token? [y/N] ").lower() not in ("y", "yes"):
            out.emit({"made": False}, human=lambda d: "no token made")
            return 0
        tok, t = approvals.create_token(scope, folder, secs, "tty")
        out.emit({"made": True, "token": tok, "id": t["id"], "scope": scope, "folder": t["folder"], "expires": t["expires"]},
                 human=lambda d: "%s\n(shown once; give it to the agent as LPC_APPROVAL_TOKEN; lpc approvals revoke %s stops it)"
                 % (d["token"], d["id"]))
        return 0
    if sub == "revoke":
        if len(argv) != 1 or argv[0].startswith("-"):
            raise out.Fail("usage", "lpc approvals revoke ID|all")
        got = approvals.revoke(argv[0])
        if not got:
            raise out.Fail("not_found", "no token %s" % out.shown_arg(argv[0]), hint="lpc approvals ls")
        out.emit({"revoked": got}, human=lambda d: "revoked %s" % ", ".join(d["revoked"]))
        return 0
    if sub == "end":
        if len(argv) != 1 or argv[0].startswith("-"):
            raise out.Fail("usage", "lpc approvals end SESSION")
        approvals.end_session(argv[0])
        out.emit({"ended": argv[0]}, human=lambda d: "ended %s" % d["ended"])
        return 0
    if sub == "log":
        n = _take(argv, "--limit")
        _rest(argv)
        from . import paths
        lines = []
        try:
            with open(os.path.join(paths.home(), "logs", "agent-audit.jsonl"), encoding="utf-8") as f:
                for line in f:
                    if '"approval.' in line:
                        try:
                            lines.append(json.loads(line))
                        except ValueError:
                            pass
        except OSError:
            pass
        lines = lines[-int(n or 50):] if (n or "50").isdigit() else lines[-50:]
        out.emit({"log": lines}, human=lambda d: "\n".join(
            "%s  %s  %s" % (_when(x.get("ts", 0)), x.get("event"), x.get("code") or x.get("token_id") or x.get("reason") or "")
            for x in d["log"]) or "no approvals yet")
        return 0
    raise out.Fail("usage", "unknown approvals command %s" % out.shown_arg(sub), hint="lpc approvals --help")
