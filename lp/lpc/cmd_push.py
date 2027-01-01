"""`lpc push [DIR]`: the folder to the person's own GitHub; makes the repo when missing (see ship.py)."""
from lp.util import LpError

from . import _args, conn, out, ship

SPEC = {
    "summary": "push the folder to GitHub with your connection or gh login: git init, a sane .gitignore and the first commit when needed,"
               " makes the repo when missing (private unless you say public), never pushes .env or key files, refuses when a secret is found",
    "usage": "lpc push [DIR] [--name NAME] [--org ORG] [--private|--public] [-m MSG]",
    "args": [{"name": "DIR", "help": "folder", "default": "."}],
    "options": [{"flag": "--name NAME", "help": "repo name for a new repo (default: the folder name)"},
                {"flag": "--org ORG", "help": "make the repo in this organization"},
                {"flag": "--private / --public", "help": "visibility of a new repo (asked once on a TTY; private otherwise)"},
                {"flag": "-m MSG", "help": "commit message"}],
    "json": {"repo": "owner/name", "url": "repo address", "created": "true when the repo was made", "private": "visibility of a new repo",
             "branch": "pushed branch", "commit": "pushed commit sha"},
    "exits": ["ok", "error", "usage", "missing_dependency", "forbidden", "conflict", "not_found", "network"],
    "prompts": "the visibility of a new repo (private or public), once",
    "example": "lpc push . --private --json",
}


def parser():
    p = _args.Parser(prog="lpc push", description=ship.__doc__)
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--name")
    p.add_argument("--org")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--private", action="store_true")
    g.add_argument("--public", action="store_true")
    p.add_argument("-m", "--message")
    return p


def run(argv):
    a = _args.parse(parser(), argv)
    private = True if a.private else False if a.public else None
    ask = (lambda q: out.ask(q, default="private")) if (out.interactive() and not out.yes()) else None
    try:
        res = ship.push(a.dir, name=a.name, org=a.org, private=private, message=a.message, yes=out.yes(), ask=ask, out=out.warn)
    except LpError as e:
        raise conn.fail_from(e)
    out.emit(res, human=lambda d: "Pushed %s (%s) to %s%s" % (d["branch"], d["commit"][:8], d.get("url") or d["remote"],
                                                              "  (new %s repo)" % ("private" if d.get("private") else "public") if d.get("created") else ""))
    return 0
