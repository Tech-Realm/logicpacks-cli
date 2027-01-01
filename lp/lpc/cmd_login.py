"""`lpc login`, `lpc logout`, `lpc whoami`: the LogicPacks account on this computer.

  lpc login                  opens logicpacks.io in the browser (Google or email sign-in as today), you click Allow, lpc finishes
                             by itself: "Signed in as @handle", with your credits. Same key as `lp login` (local vault, never shown).
  lpc login --no-open        ssh / headless: prints the link and the code; approve it on any device, lpc finishes by itself
  lpc login --with-key       paste a LogicPacks key made on logicpacks.io/access (read from stdin, never echoed)
  lpc login --start | --finish   for agents: --start prints {verify_url, user_code} and returns; --finish waits for the approval
  lpc login --force          sign in again (another account)
  lpc logout                 forget the key here (and switch it off on the account when this computer can)
  lpc whoami [--cached]      who, plan, AI / Studio / GPU credits, the account's key names, the API state

Global flags (--json, --yes, --no-input, --no-open) and exit codes follow lp/lpc/out.py (lpc agent-help): 0 ok, 2 usage,
3 not signed in (whoami), 4 api_unavailable (the LogicPacks API is not answering: own keys keep working), 5 needs_confirm,
6 not_found, 11 timeout, 13 forbidden (key refused), 130 interrupted. Errors in --json: {"ok": false, "exit_code", "error": {code, message, hint}}.
"""
import argparse
import io
import os
import sys
import time

from . import account, out

OK, SIGNED_OUT = 0, 3
PASS_GLOBALS = ("--json", "--yes", "--no-open")      # the router turns these into out.json_mode() / out.yes() / out.no_open()
SPEC = {
    "summary": "connect your LogicPacks account: the browser signs in (logicpacks.io), lpc finishes by itself; credits and vault keys",
    "usage": "lpc login [--no-open] [--with-key] [--start | --finish] [--force]",
    "args": [],
    "options": [{"flag": "--no-open", "help": "print the link and code (ssh, headless); approve on any device"},
                {"flag": "--with-key", "help": "read a LogicPacks key (lpk_...) from stdin instead of the browser"},
                {"flag": "--start", "help": "agents: print {verify_url, user_code} and return"},
                {"flag": "--finish", "help": "agents: wait for the approval of a --start code"},
                {"flag": "--force", "help": "sign in again, also when already signed in"}],
    "json": {"handle": "account handle", "plan": "plan name", "credits": "{ai_usd, studio_usd, gpu_credits, compute_credits}",
             "account_keys": "[names of the account's vault keys, used through keyd]"},
    "exits": ["ok", "error", "usage", "api_unavailable", "not_found", "timeout", "forbidden", "interrupted"],
    "prompts": None,
    "example": "lpc login --no-open --json",
}
OFFLINE_TEXT = ("The LogicPacks API is not answering right now (%s), so lpc cannot sign you in. "
                "Everything that runs on your own keys keeps working.")
OFFLINE_HINT = "try `lpc login` again later; own keys and local models work without it"


class _Args(argparse.ArgumentParser):
    def error(self, message):
        raise out.Fail("usage", out.clean_usage(message), hint="%s --help" % self.prog)


def _parse(p, argv):
    return p.parse_args(out.strip_globals(argv))      # also when a command is called directly with --json in argv


def _offline():
    raise out.Fail("api_unavailable", OFFLINE_TEXT % account.api_base(), hint=OFFLINE_HINT)


def _money(v):
    return "$%.2f" % v if isinstance(v, (int, float)) else "?"


def credits_line(st):
    c = st.get("credits") or {}
    parts = ["AI %s" % _money(c.get("ai_usd"))]
    if c.get("studio_usd") is not None:
        parts.append("Studio %s" % _money(c["studio_usd"]))
    if c.get("gpu_credits") is not None:
        parts.append("GPU %g credits" % c["gpu_credits"])
    if c.get("compute_credits") is not None:
        parts.append("compute %g" % c["compute_credits"])
    return ", ".join(parts)


def _lplogin():
    """lp's device flow (lp/lplogin.py), pointed at the API lpc uses."""
    from lp import lplogin
    lplogin.API = account.api_base()
    return lplogin


def _result(handle):
    """The account after a sign-in, as the command's result dict (also used by lpc init)."""
    try:
        st = account.refresh()
    except account.Offline as e:
        st = dict(account.load(), handle=handle)
        out.say("Signed in, but the account did not answer for credits (%s); `lpc whoami` tries again." % e)
    except account.Revoked as e:
        raise out.Fail("forbidden", "the new key was refused right away (%s)" % e, hint="lpc login --force")
    return {"handle": st.get("handle") or handle, "plan": st.get("plan"), "credits": st.get("credits"),
            "account_keys": [k["name"] for k in st.get("keys") or []], "stored": "LOGICPACKS_API_KEY in the local vault (this computer only)"}


def _human(r):
    if r.get("already"):
        return "Already signed in as @%s (lpc login --force for another account)." % (r.get("handle") or "?")
    text = "Signed in as @%s%s. Credits: %s." % (r.get("handle") or "?", " (%s)" % r["plan"] if r.get("plan") else "", credits_line(r))
    if r.get("account_keys"):
        text += "\nKeys from your account (used through keyd, never shown): " + ", ".join(r["account_keys"])
    return text


def login_parser(prog="lpc login"):
    p = _Args(prog=prog)
    p.add_argument("--no-open", "--no-browser", dest="no_open", action="store_true")
    p.add_argument("--start", action="store_true")
    p.add_argument("--finish", action="store_true")
    p.add_argument("--with-key", dest="with_key", action="store_true")
    p.add_argument("--force", action="store_true")
    return p


def do_login(a):
    """Sign in (a: login_parser() args). Returns the result dict; raises out.Fail. Prints only progress (out.say)."""
    from lp.util import LpError
    if account.signed_in() and not (a.force or a.finish or a.start or a.with_key):
        st = account.load()
        try:
            st = account.refresh()
        except (account.Offline, account.Revoked):
            pass
        return {"already": True, "handle": st.get("handle"), "plan": st.get("plan"), "credits": st.get("credits")}
    if not account.api_up():
        _offline()
    L = _lplogin()
    try:
        if a.with_key:
            return _with_key(L)
        if a.finish:
            pend = L.pending() if hasattr(L, "pending") else L.util.load_json(L.util.path(L.PENDING), None)
            if not pend:
                raise out.Fail("not_found", "no sign-in is waiting", hint="lpc login --start first")
            return _result(L.wait(pend).get("handle"))
        d = L.start()
        if a.start:
            return {"verify_url": d["verify_url"], "user_code": d["user_code"], "expires_in": d.get("expires_in"),
                    "next": "Open verify_url, sign in, check the code and click Allow; then run `lpc login --finish`."}
        out.say("Sign in to LogicPacks: open this link and click Allow (the code there: %s)\n  %s" % (d["user_code"], d["verify_url"]))
        if not (a.no_open or out.no_open()) and L._can_open_browser():
            try:
                import webbrowser
                webbrowser.open(d["verify_url"])
            except Exception:
                pass
        out.say("Waiting for the browser ... (Ctrl-C to stop)")
        sys.stdout.flush()
        sys.stderr.flush()
        return _result(L.wait(d).get("handle"))
    except LpError as e:
        if "cannot reach" in str(e):
            _offline()
        if "expired" in str(e):
            raise out.Fail("timeout", str(e), hint="lpc login")
        raise out.Fail("error", str(e))


def login(argv):
    a = _parse(login_parser(), argv)
    r = do_login(a)
    if a.start:
        out.emit(r, human=lambda d: out.dumps(dict({"ok": True}, **d)))      # JSON either way, like `lp login --start`: it is for agents
    else:
        out.emit(r, human=_human)
    return OK


def _with_key(L):
    if out.stdin_tty() and not out.json_mode():
        import getpass
        key = getpass.getpass("Paste your LogicPacks key (from logicpacks.io/access; not shown): ")
    else:
        key = sys.stdin.readline() if sys.stdin else ""
    key = (key or "").strip()
    if not key.startswith("lpk_") or len(key) < 20:
        raise out.Fail("usage", "that does not look like a LogicPacks key (lpk_...)", hint="make one on https://logicpacks.io/access?tab=keys")
    try:
        st = account.refresh(key=key)
    except account.Revoked as e:
        raise out.Fail("forbidden", "LogicPacks refused that key (%s)" % e, hint="make a new key on https://logicpacks.io/access?tab=keys")
    except account.Offline:
        _offline()
    L._store({"secret": key, "handle": st.get("handle"), "key": {"name": "pasted key"}})
    return _result(st.get("handle"))


def logout(argv):
    _parse(_Args(prog="lpc logout"), argv)
    had = account.signed_in() and not os.environ.get(account.KEY)
    st = account.load()
    L = _lplogin()
    old, sys.stdout = sys.stdout, io.StringIO()
    try:
        L.logout(argparse.Namespace())
        text = sys.stdout.getvalue()
    finally:
        sys.stdout = old
    account.forget()
    off = "switched off on your account" in text
    res = {"was_signed_in": had, "handle": st.get("handle"), "key_switched_off": off}
    if os.environ.get(account.KEY):
        res["note"] = "LOGICPACKS_API_KEY is still set in this shell's env"

    def human(r):
        if not had:
            msg = "This computer had no LogicPacks sign-in."
        elif off:
            msg = "Signed out of @%s here, and this computer's key is switched off on your account." % (st.get("handle") or "?")
        else:
            msg = ("Signed out of @%s here: the key is gone from this computer. Switch it off everywhere: https://logicpacks.io/access?tab=keys"
                   % (st.get("handle") or "?"))
        return msg + ("\n(LOGICPACKS_API_KEY is still set in this shell's env.)" if r.get("note") else "")
    out.emit(res, human=human)
    return OK


def whoami(argv):
    p = _Args(prog="lpc whoami")
    p.add_argument("--cached", action="store_true", help="no network: what lpc knew last")
    a = _parse(p, argv)
    note = None
    if account.signed_in() and not a.cached:
        if account.api_up(timeout=2.0):
            try:
                account.refresh(timeout=4.0)
            except account.Revoked as e:
                note = "The account refused this computer's key (%s): run `lpc login --force`." % e
            except account.Offline as e:
                note = "The account did not answer (%s): showing what lpc knew last." % e
        else:
            note = "The LogicPacks API is not answering (%s): showing what lpc knew last; own keys keep working." % account.api_base()
    s = account.summary()
    if note:
        s["note"] = note

    def human(s):
        lines = []
        if s["signed_in"]:
            lines.append("@%s%s" % (s["handle"] or "?", " (%s)" % s["plan"] if s["plan"] else ""))
            lines.append("Credits: " + credits_line({"credits": s["credits"]}))
            if s["account_keys"]:
                lines.append("Keys from your account (through keyd, never shown): " + ", ".join(s["account_keys"]))
            if s["checked"]:
                lines.append("Checked %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(s["checked"])))
        else:
            lines.append("Not signed in to LogicPacks (`lpc login` for credits; own keys work without it).")
        if s["own_keys"]:
            lines.append("Own keys on this computer: " + ", ".join(s["own_keys"]))
        lines.append("LogicPacks API: %s (%s)" % ({True: "answering", False: "not answering", None: "not checked yet"}[s["api"]], s["api_base"]))
        if note:
            lines.append(note)
        return "\n".join(lines)
    if s["signed_in"]:
        out.emit(s, human=human)
        return OK
    out.emit(dict(s, error={"code": "not_signed_in", "message": "not signed in to LogicPacks", "hint": "lpc login"}), human=human)
    return SIGNED_OUT


def offer(interactive=None):
    """For the first `lpc .` (router / hub): when there is no account and the API answers, ask once whether to sign in.
    Returns "signed_in" | "own_keys" | "skipped" | "offline". Asks at most once per computer (LP_HOME/lpc-offered).
    Never asks without a TTY, under --json / --no-input (out.interactive())."""
    if account.signed_in():
        return "signed_in"
    marker = os.path.join(account._home(), "lpc-offered")
    if os.path.exists(marker):
        return "skipped"
    interactive = out.interactive() if interactive is None else interactive
    if not interactive:
        return "skipped"
    if not account.api_up(timeout=1.5):
        return "offline"
    open(marker, "w").close()
    sys.stderr.write("Sign in to LogicPacks for AI / Studio / GPU credits? [Y = sign in, o = use my own keys, n = later] ")
    sys.stderr.flush()
    ans = (sys.stdin.readline() or "").strip().lower()
    if ans in ("", "y", "yes"):
        try:
            return "signed_in" if login([]) == OK else "skipped"
        except out.Fail as f:
            sys.stderr.write("lpc login: %s\n" % f.message)
            return "offline" if f.code == "api_unavailable" else "skipped"
    return "own_keys" if ans.startswith("o") else "skipped"


def run(argv):
    """`lpc login ...` (the router passes what follows `login` and wraps it in out.run)."""
    return login(list(argv))


def _unknown(argv):
    raise out.Fail("usage", "python -m lp.lpc.cmd_login login | logout | whoami | init [...]")


def main(argv=None):
    """python -m lp.lpc.cmd_login login|logout|whoami|init ... (same as the router)."""
    argv = out.strip_globals(sys.argv[1:] if argv is None else argv)
    name, rest = (argv[0], argv[1:]) if argv else ("login", [])
    if name == "init":
        from . import cmd_init
        return out.run("init", cmd_init.run, rest)
    fn = {"login": login, "logout": logout, "whoami": whoami}.get(name)
    if not fn:
        fn = _unknown
    return out.run(name, fn, rest)


if __name__ == "__main__":
    sys.exit(main())
