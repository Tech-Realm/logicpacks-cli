"""`logicpacks contributor grant|revoke`: give an outside contributor temporary REAL access for a repo pack (maintainer side).

  logicpacks contributor grant @h KEY --for 1d --profile read-only [--pr N]     a LogicPacks key grant to @h (they accept it)
  logicpacks contributor grant --link KEY --for 1d --profile read-only [--pr N] a link for someone with no account
  logicpacks contributor grant @h --private-part                                 share the repo's private part (then re-push)
  logicpacks contributor revoke @h KEY | --link LINK_ID

The contributor never sees the key value: LogicPacks keys mint a per-person overlay key that proxies the provider from the
maintainer's machine. A profile (e.g. read-only) is REQUIRED for real access and is enforced by the overlay rules; if this lp
has no overlay rules, granting fails closed instead of handing out full access. After expiry `logicpacks up` falls back to
mocks with a clear line.
"""
import shutil
import subprocess
import json
import time
import sys

from . import util
from .util import LpError


def _overlay_profile(key, who, profile, ttl):
    """Attach an overlay profile to the grant. Provided by the [overlay] work (lp/overlay); fail closed when absent."""
    if profile in (None, "", "none", "full"):
        if profile in (None, ""):
            raise LpError("a contributor grant needs --profile (e.g. read-only); use --profile full only if you mean full access")
        return None
    try:
        from .overlay import grants as ogrants   # noqa: F401  (lp/overlay/grants.py from the overlay workstream)
    except ImportError:
        raise LpError("this lp has no keys overlay rules yet, so profile %r cannot be enforced; not granting real access "
                      "(update lp, or use --profile full deliberately)" % profile)
    return ogrants.apply_profile(key=key, who=who, profile=profile, ttl=ttl)


def _link(key, ttl, profile):
    try:
        from . import links   # lp/links.py from the identity workstream (no-account links)
    except ImportError:
        raise LpError("no-account links are not in this lp yet; grant to an @handle instead (they can make one with logicpacks login)")
    return links.create(kind="key", target=key, ttl=ttl, overlay_profile=profile)


def _pr_note(pr, text):
    if not pr:
        return None
    if not shutil.which("gh"):
        return "gh not installed: PR note skipped"
    r = subprocess.run(["gh", "pr", "comment", str(pr), "--body", text], capture_output=True, text=True)
    return "PR #%s noted" % pr if r.returncode == 0 else "PR note failed: %s" % (r.stderr or "").strip()[:200]


def grant(who=None, key=None, link=False, ttl="1d", profile=None, pr=None, private_part=False, root="."):
    secs = util.parse_ttl(ttl)
    out = {}
    if private_part:
        from . import privpart, repo, simple
        r = repo.need_root(root)
        m = repo.load_manifest(r)
        sid = (m.get("registry") or {}).get("space") or privpart.space_for(simple.handle(), m["name"])
        if not who:
            raise LpError("--private-part needs @handle")
        res, line = simple.share("space:%s" % sid, who, role="read")
        out["private_part"] = line + " After they accept, run `logicpacks push --private-part` again so it is sealed for their devices."
        if not key:
            return out
    if not key:
        raise LpError("which key? e.g. logicpacks contributor grant @h STRIPE_SECRET_KEY --for 1d --profile read-only")
    if link:
        if profile in (None, ""):
            raise LpError("a contributor grant needs --profile (e.g. read-only); use --profile full only if you mean full access")
        if profile not in ("full", "none"):
            try:
                from .overlay import grants as _og  # noqa: F401
            except ImportError:
                raise LpError("this lp has no keys overlay rules yet, so profile %r cannot be enforced; not granting real access" % profile)
        lk = _link(key, secs, profile)
        if profile not in ("full", "none"):
            _overlay_profile(key, "link:%s" % (lk.get("id") if isinstance(lk, dict) else lk), profile, secs)
        out["link"] = lk
        text = "LogicPacks: temporary %s access to %s for %s (no account needed). Run `logicpacks up` after opening the link." % (
            profile, key, ttl)
    else:
        if not who:
            raise LpError("grant to @handle or --link")
        from . import simple
        _overlay_profile(key, who.lstrip("@"), profile, secs)   # fail closed BEFORE anything is shared
        r, line = simple.share(key, who, ttl=ttl)
        out["invite"] = r.get("id")
        out["line"] = line
        text = "LogicPacks: @%s was offered temporary %s access to %s for %s (they accept with `logicpacks invites`)." % (
            who.lstrip("@"), profile, key, ttl)
    out["pr"] = _pr_note(pr, text)
    return out


def revoke(who=None, key=None, link_id=None):
    if link_id:
        try:
            from . import links
        except ImportError:
            raise LpError("no-account links are not in this lp yet")
        return links.revoke(link_id)
    if not (who and key):
        raise LpError("revoke @handle KEY, or --link LINK_ID")
    from . import simple
    return simple.unshare(key, who)


def cmd_contributor(a):
    if a.action == "grant":
        who = next((x for x in a.args if x.startswith("@")), None)
        key = a.link or next((x for x in a.args if not x.startswith("@")), None)
        res = grant(who, key, link=bool(a.link), ttl=a.for_, profile=a.profile, pr=a.pr, private_part=a.private_part)
    else:
        who = next((x for x in a.args if x.startswith("@")), None)
        key = next((x for x in a.args if not x.startswith("@")), None)
        res = revoke(who, key, a.link)
    for k, v in (res or {}).items() if isinstance(res, dict) else []:
        if not v:
            continue
        if isinstance(v, dict) and (v.get("url") or v.get("code")):
            url = v.get("url") or "https://logicpacks.io/j/%s" % v.get("code")
            sys.stdout.write("link: %s (id %s%s)\n  give it to them (no account): logicpacks join %s\n  revoke: logicpacks link revoke %s\n"
                             % (url, v.get("id"), (", expires " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(v["exp"])))
                                if v.get("exp") else "", url, v.get("id")))
        elif isinstance(v, (dict, list)):
            sys.stdout.write("%s: %s\n" % (k, json.dumps(v, default=str)))
        else:
            sys.stdout.write("%s: %s\n" % (k, v))
    return 0


def add_parser(sub):
    x = sub.add_parser("contributor", help="maintainers: grant|revoke an outside contributor temporary real access (overlay profile)")
    x.add_argument("action", choices=["grant", "revoke"])
    x.add_argument("args", nargs="*", help="@handle and/or KEY_NAME")
    x.add_argument("--link", metavar="KEY", help="grant: a no-account link for KEY; revoke: the link id")
    x.add_argument("--for", dest="for_", default="1d", help="how long (30m, 12h, 1d, 7d)")
    x.add_argument("--profile", help="overlay profile, e.g. read-only (required; enforced by keys overlay rules)")
    x.add_argument("--pr", help="also leave a note on this PR number (gh)")
    x.add_argument("--private-part", action="store_true", help="share the repo's private part with @handle")
    x.set_defaults(fn=cmd_contributor)
