"""`lpc approve CODE`: a person allows (or denies) what an AI agent asked for, once or for the rest of its session.

An agent that needs a person's yes (first: attaching a file to an email) stops with exit 5 and a code, like K7QM-4XPD.
Run `lpc approve K7QM-4XPD` yourself in a terminal: it shows the file (name, full path, size, type), the recipients and
which agent asked, then asks. Answer y (allow once), all (allow everything of this kind for that agent's session:
dangerous), or anything else (deny). The agent reruns its command and it goes through once.

Only a person at a terminal can approve: never with --json, --yes or --no-input, never under an AI agent, and never from
the asking agent's own process tree. Codes are single use and expire after 10 minutes.
"""
import time

from . import out

SPEC = {
    "summary": "allow an agent's needs_confirm code",
    "usage": "lpc approve CODE",
    "args": [{"name": "CODE", "help": "the code the agent printed, like K7QM-4XPD"}],
    "options": [],
    "json": {"code": "the code", "decision": "once | session | deny"},
    "exits": ["ok", "usage", "not_found", "forbidden"],
    "prompts": None,              # a person's typed answer on the terminal; never --yes, never an agent
    "destructive": False,
    "example": "lpc approve K7QM-4XPD",
}


def _size(n):
    for u in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d %s" % (n, u)) if u == "bytes" else ("%.1f %s" % (n, u))
        n /= 1024.0


def card_text(p):
    s = p["summary"]
    L = ["%s asks to %s:" % (s.get("agent") or "An agent", "attach files to an email" if p["scope"] == "mail.attach" else p["scope"])]
    for f in s.get("files") or []:
        L.append("  %s  (%s, %s)" % (f["name"], f.get("type") or "?", _size(f.get("size") or 0)))
        L.append("    %s" % f["path"])
    if p["scope"] == "mail.attach":
        L.append("  To: %s" % (", ".join(s.get("recipients") or []) or "(no recipients yet)"))
    L.append("  Code %s, expires in %d min" % (p["code"][:4] + "-" + p["code"][4:], max(0, int((p["expires"] - time.time()) // 60))))
    return "\n".join(L)


def run(argv):
    from . import approvals
    if any(a in ("-h", "--help") for a in argv) or argv[:1] == ["help"]:
        out.emit({"help": __doc__.strip()}, human=lambda d: d["help"])
        return 0
    if len(argv) != 1 or argv[0].startswith("-"):
        raise out.Fail("usage", "lpc approve CODE", hint="the code is in the agent's needs_confirm answer; lpc approvals pending")
    c = approvals.norm_code(argv[0])
    p = approvals._get("pending", c) if c else None
    if not p or p.get("expires", 0) <= time.time():
        raise out.Fail("not_found", "no such code waiting (wrong, used or expired): %s" % out.shown_arg(argv[0]),
                       hint="lpc approvals pending")
    why = approvals.approver_problem(p.get("requester"))
    if why:
        approvals.audit("approval.refused_approver", code=c, scope=p["scope"], reason=why)
        raise out.Fail("forbidden", "not approved: %s" % why, hint="the person runs `lpc approve %s` in their own terminal, "
                       "or uses the Mail page" % approvals.show_code(c))
    out.warn(card_text(p))
    out.warn("\x1b[31m'all' allows every %s from this agent until its session ends (no more cards). Dangerous.\x1b[0m"
             % p["scope"])
    a = approvals.read_tty("Allow once? [y / all / N] ").lower()
    decision = {"y": "once", "yes": "once", "all": "session"}.get(a, "deny")
    if decision == "session":
        b = approvals.read_tty("Type 'allow all' to confirm: ").lower()
        if b != "allow all":
            decision = "deny"
    r = approvals.decide(c, decision, "tty")
    out.emit(r, human=lambda d: {"once": "allowed once: the agent can run it now",
                                 "session": "allowed for the rest of this agent session (lpc approvals ls / revoke)",
                                 "deny": "denied: nothing was done"}[d["decision"]])
    return 0
