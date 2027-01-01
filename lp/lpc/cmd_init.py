"""`lpc init [DIR] [--no-login] [--yes] [--no-open] [--json]`: get a folder ready for lpc.

1. The account: signs in when there is no LogicPacks key here and the API answers. Asks first through out.confirm (--yes says
   yes; without a TTY and without --yes it exits 5 needs_confirm); --no-login skips it (own keys only). The API down is said
   plainly and init goes on: own keys keep working.
2. The folder: the pack setup (.logicpacks/ + LOGICPACKS.md) through lp.lpc.packinit (M3) when it is there.
Result: {folder, account: signed_in|own_keys|offline|skipped, handle, credits, folder_setup}. Exit codes: lp/lpc/out.py.
"""
import os

from . import account, out
from .cmd_login import OFFLINE_TEXT, _Args, _parse, do_login, login_parser

PASS_GLOBALS = ("--json", "--yes", "--no-open")
SPEC = {
    "summary": "sign in when needed (asks; --yes signs in) and set the folder up for lpc",
    "usage": "lpc init [DIR] [--no-login] [--no-open]",
    "args": [{"name": "DIR", "help": "folder", "default": "."}],
    "options": [{"flag": "--no-login", "help": "no account: own keys only"}, {"flag": "--no-open", "help": "print the sign-in link, open no browser"}],
    "json": {"folder": "absolute folder path", "account": "signed_in | own_keys | offline | skipped", "handle": "account handle or null",
             "folder_setup": "what the pack setup did"},
    "exits": ["ok", "error", "usage", "needs_confirm", "api_unavailable", "not_found", "timeout", "forbidden", "interrupted"],
    "prompts": "Sign in to LogicPacks? (--yes signs in, --no-login skips)",
    "example": "lpc init . --yes --no-open --json",
}


def init(argv):
    p = _Args(prog="lpc init")
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--no-login", dest="no_login", action="store_true")
    p.add_argument("--no-open", "--no-browser", dest="no_open", action="store_true")
    a = _parse(p, argv)
    folder = os.path.abspath(a.dir)
    if not os.path.isdir(folder):
        raise out.Fail("not_found", "no folder %s" % folder)
    res = {"folder": folder, "account": None, "handle": None, "folder_setup": None}
    if account.signed_in():
        res["account"] = "signed_in"
        res["handle"] = account.load().get("handle")
    elif a.no_login:
        res["account"] = "own_keys"
    elif not account.api_up():
        res["account"] = "offline"
        out.say(OFFLINE_TEXT % account.api_base() + " Setting the folder up without an account.")
    elif out.confirm("Sign in to LogicPacks for AI / Studio / GPU credits?", default=True):
        la = login_parser().parse_args(["--no-open"] if a.no_open else [])
        r = do_login(la)
        res.update(account="signed_in", handle=r.get("handle"), credits=r.get("credits"))
        out.say("Signed in as @%s." % (r.get("handle") or "?"))
    else:
        res["account"] = "skipped"
    try:
        from . import packinit       # M3
    except ImportError:
        packinit = None
    if packinit is not None and hasattr(packinit, "ensure"):
        try:
            res["folder_setup"] = packinit.ensure(folder) or "done"
        except Exception as e:
            raise out.Fail("error", "folder setup failed: %s" % e, account=res["account"])
    else:
        res["folder_setup"] = "not in this build"
    out.emit(res, human=lambda r: "lpc init %s: account %s, folder setup %s" % (r["folder"], r["account"], r["folder_setup"]))
    return 0


def run(argv):
    return init(list(argv))
