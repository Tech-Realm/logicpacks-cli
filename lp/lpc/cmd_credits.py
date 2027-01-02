"""`lpc credits [--json] [--cached]`: your LogicPacks credits (AI, Studio, GPU), the credits part of `lpc whoami`.
Exit 0 with the numbers, 3 not signed in, 4 the LogicPacks API is not answering (the last known numbers ride along)."""
from . import account, out
from .cmd_login import _Args, _parse, credits_line

PASS_GLOBALS = ("--json",)
SPEC = {
    "summary": "your LogicPacks credits: AI, Studio and GPU (the credits part of lpc whoami)",
    "usage": "lpc credits [--cached]",
    "args": [],
    "options": [{"flag": "--cached", "help": "no network: what lpc knew last"}],
    "json": {"handle": "account handle", "plan": "plan or null",
             "credits": "{ai_usd, studio_usd, gpu_credits, compute_credits} (the same object as lpc whoami)",
             "checked": "when the numbers were fetched (unix time) or null", "api": "true | false | null (not checked)"},
    "exits": ["ok", "error", "usage", "not_signed_in", "api_unavailable"],
    "prompts": None,
    "example": "lpc credits --json",
}


def run(argv):
    p = _Args(prog="lpc credits")
    p.add_argument("--cached", action="store_true", help="no network: what lpc knew last")
    a = _parse(p, list(argv))
    if not account.signed_in():
        raise out.Fail("not_signed_in", "not signed in to LogicPacks: no credits here (own keys work without them)",
                       hint="lpc login, or your own key: lpc keys add <provider>")
    if not a.cached:
        why = None
        if not account.api_up(timeout=2.0):
            why = "the LogicPacks API is not answering (%s)" % account.api_base()
        else:
            try:
                account.refresh(timeout=4.0)
            except account.Revoked as e:
                raise out.Fail("not_signed_in", "the account refused this computer's key (%s)" % e, hint="lpc login --force")
            except account.Offline as e:
                why = "the account did not answer (%s)" % e
        if why:
            s = account.summary()
            raise out.Fail("api_unavailable", "%s, so lpc cannot show your credits now. Last known: %s." % (why, credits_line(s)),
                           hint="try again in a minute, or lpc credits --cached; own keys keep working", credits=s["credits"],
                           checked=s["checked"])
    s = account.summary()
    r = {"handle": s["handle"], "plan": s["plan"], "credits": s["credits"], "checked": s["checked"], "api": s["api"]}
    out.emit(r, human=lambda r: "@%s%s: %s" % (r["handle"] or "?", " (%s)" % r["plan"] if r["plan"] else "", credits_line(r)))
    return 0
