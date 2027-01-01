"""`lpc connect cloudflare|github|ls|rm`: the person's own Cloudflare and GitHub, kept in the local key store (see conn.py)."""
from lp.util import LpError

from . import _args, conn, out

SPEC = {
    "summary": "connect your own Cloudflare or GitHub (kept in the local key store, never printed): Cloudflare by wrangler sign-in"
               " (a link and a code) or a token; GitHub from your gh login, a code you approve on github.com, or a token. ls / rm too",
    "usage": "lpc connect cloudflare|github [--token-stdin | --token-env VAR] | lpc connect ls | lpc connect rm NAME [--logout]",
    "args": [{"name": "WHAT", "help": "cloudflare | github | ls | rm", "default": "ls"}, {"name": "NAME", "help": "for rm: cloudflare | github"}],
    "subcommands": {"cloudflare": "wrangler sign-in, or a token; JSON {connected, how, account {id, name}, hint}",
                    "github": "your gh login, else a code you approve on github.com, or a token; JSON {connected, how, login, scopes, hint}",
                    "ls": "what is connected (the default)", "rm": "forget a connection; JSON {removed, had}"},
    "options": [{"flag": "--token-stdin", "help": "read the token from stdin (never pass a token as an argument)"},
                {"flag": "--token-env VAR", "help": "read the token from this environment variable"},
                {"flag": "--no-gh", "help": "github: do not import or start a gh login"},
                {"flag": "--device", "help": "github: LogicPacks' device sign-in even when a gh login is there"},
                {"flag": "--allow-delete", "help": "github: also ask for delete_repo (only when you want the agent to delete repos)"},
                {"flag": "--logout", "help": "rm: also sign wrangler / gh out on this computer"}],
    "json": {"connections": "ls: [{name, connected, how, account | login, hint}] (tokens never; see subcommands for connect/rm)"},
    "exits": ["ok", "error", "usage", "needs_confirm", "missing_dependency", "forbidden", "network", "unsupported"],
    "prompts": "a hidden token prompt on a TTY when no other way to sign in is there",
    "example": "lpc connect github --json",
}


def parser():
    p = _args.Parser(prog="lpc connect", description=conn.__doc__)
    p.add_argument("what", nargs="?", default="ls", choices=["cloudflare", "github", "ls", "rm"])
    p.add_argument("name", nargs="?")
    p.add_argument("--token-stdin", action="store_true")
    p.add_argument("--token-env", metavar="VAR")
    p.add_argument("--no-gh", action="store_true")
    p.add_argument("--device", action="store_true")
    p.add_argument("--allow-delete", action="store_true")
    p.add_argument("--logout", action="store_true")
    return p


def _ls_text(rows):
    lines = []
    for r in rows:
        if r.get("connected"):
            lines.append("  %-10s %s" % (r["name"], conn.describe(conn.records().get(r["name"]) or {}, r["name"])))
        else:
            lines.append("  %-10s not connected%s  (lpc connect %s)" % (r["name"], ": " + r["problem"] if r.get("problem") else "", r["name"]))
    return "\n".join(lines)


def run(argv):
    a = _args.parse(parser(), argv)
    try:
        if a.what == "ls":
            rows = conn.ls()
            out.emit({"connections": rows}, human=lambda d: _ls_text(rows))
            return 0
        if a.what == "rm":
            if a.name not in conn.NAMES:
                raise out.Fail("usage", "which one? lpc connect rm cloudflare|github")
            had = conn.rm(a.name, logout=a.logout)
            out.emit({"removed": a.name, "had": had}, human=lambda d: ("%s: connection removed from this computer" if had else "%s was not connected") % a.name)
            return 0
        if a.what == "cloudflare":
            rec = conn.connect_cloudflare(token_stdin=a.token_stdin, token_env=a.token_env,
                                          wrangler=False if (a.token_stdin or a.token_env) else None, json_out=False)
        else:
            rec = conn.connect_github(token_stdin=a.token_stdin, token_env=a.token_env, from_gh=False if a.no_gh else None, device=a.device,
                                      allow_delete=a.allow_delete)
    except LpError as e:
        raise conn.fail_from(e)
    out.emit(dict({"connected": a.what}, **{k: v for k, v in rec.items() if k != "accounts"}), human=lambda d: conn.describe(rec, a.what))
    return 0
