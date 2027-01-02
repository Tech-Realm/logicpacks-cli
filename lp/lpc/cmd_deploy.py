"""`lpc deploy [DIR]`: the folder to the person's own Cloudflare (Pages or Workers), optional custom domain, checked live (see ship.py)."""
from lp.util import LpError

from . import _args, conn, out, preview, ship

SPEC = {
    "summary": "deploy the folder to your Cloudflare: a static site / Vite / Next export to Pages, a Worker (wrangler.toml or worker.js)"
               " to Workers; --domain attaches a host on your zone; prints the live URL and checks it answers HTTP 200",
    "usage": "lpc deploy [DIR] [--name NAME] [--domain HOST] [--branch B] [--preview] [--replace] [--no-verify] [--wait S]",
    "args": [{"name": "DIR", "help": "folder", "default": "."}],
    "options": [{"flag": "--name NAME", "help": "Pages project / Worker name (default: the folder name, then what was used last)"},
                {"flag": "--domain HOST", "help": "attach this host on one of your Cloudflare zones"},
                {"flag": "--branch B", "help": "Pages branch (main = production); with --preview the preview's name"},
                {"flag": "--preview", "help": "per-branch preview, production untouched: Pages branch alias or a Workers version"
                                              " preview URL (branch from git, detached HEAD = short sha; see docs/lpc/deploy.md)"},
                {"flag": "--replace", "help": "point an existing DNS record at this deploy (never done without it)"},
                {"flag": "--no-verify", "help": "do not wait for HTTP 200"},
                {"flag": "--wait S", "help": "seconds to wait for HTTP 200 (default 90)"}],
    "json": {"kind": "pages | worker", "url": "live address", "project": "Pages project", "worker": "Worker name",
             "verified": "true when the URL answered HTTP 200", "status": "last HTTP status", "domain_url": "https://HOST with --domain",
             "domain_verified": "true when the domain answered HTTP 200",
             "preview": "--preview: true; also branch, branch_source (flag|env|git|detached), alias, production=false,"
                        " deployment_url (pages), version_id + version_url + url_guessed (worker: true when wrangler printed no"
                        " preview URL and lpc built it, so it may not exist)"},
    "exits": ["ok", "error", "usage", "missing_dependency", "forbidden", "not_found", "conflict", "limit", "network", "timeout", "interrupted",
              "terminated"],
    "prompts": None,
    "example": "lpc deploy . --domain app.example.com --json",
}


def parser():
    p = _args.Parser(prog="lpc deploy", description=ship.__doc__)
    p.add_argument("dir", nargs="?", default=".")
    p.add_argument("--name")
    p.add_argument("--domain")
    p.add_argument("--branch")
    p.add_argument("--preview", action="store_true")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--no-verify", action="store_true")
    p.add_argument("--wait", type=int, default=90)
    return p


def _human(res):
    lines = ["Live: %s" % res["url"]]
    if "verified" in res:
        lines.append("  checked: %s" % ("HTTP 200 in %s s" % res["verify_secs"] if res["verified"] else
                                        "no HTTP 200 yet (last answer: %s); it can take a minute, open the link again" % (res["status"] or "none")))
    if res.get("domain"):
        lines.append("Domain: %s  (%s)" % (res["domain_url"], "HTTP 200" if res.get("domain_verified") else
                                          "attached; the certificate and DNS can take a few minutes" if "domain_verified" in res else "attached"))
    return "\n".join(lines)


def run(argv):
    a = _args.parse(parser(), argv)
    if a.preview:
        return _preview(a)
    try:
        res = ship.deploy(a.dir, name=a.name, domain=a.domain, branch=a.branch, replace=a.replace, check=not a.no_verify, wait=a.wait,
                          out=out.warn)
    except LpError as e:
        raise conn.fail_from(e)
    if res.get("verified") is False:
        out.say(_human(res))
        raise out.Fail("timeout", "deployed, but %s did not answer HTTP 200 within %d s (last: %s)" % (res["url"], a.wait, res["status"] or "none"),
                       hint="open the link again in a minute", **res)
    out.emit(res, human=_human)
    return 0


def _preview(a):
    if a.domain or a.replace:
        raise out.Fail("usage", "--preview never attaches a domain or changes DNS (those belong to production)",
                       hint="lpc deploy --preview, then lpc deploy --domain HOST for production")
    try:
        res = preview.deploy(a.dir, name=a.name, branch=a.branch, check=not a.no_verify, wait=a.wait, out=out.warn)
    except LpError as e:
        raise conn.fail_from(e)
    if res.get("verified") is False:
        out.say(preview.text(res))
        raise out.Fail("timeout", "preview uploaded, but %s did not answer HTTP 200 within %d s (last: %s)" % (res["url"], a.wait, res["status"] or "none"),
                       hint=res.get("note") or "open the link again in a minute", **res)
    out.emit(res, human=preview.text)
    return 0
