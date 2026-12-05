"""`logicpacks share-repo [path]`: share YOUR repo the way you just received one. No account.

Public GitHub repo -> asks the converter for a draft anonymously (as any visitor of logicpacks.io can), prints
https://logicpacks.io/<owner>/<repo> and the one prompt to give an agent, and how to make the pack live in the repo.
Private repo or no GitHub remote -> nothing leaves this machine; it explains that the link works once the repo is on
GitHub, and that private parts are shared with links later. The converter's owner token stays in ~/.logicpacks/drafts.json.
A reshare is counted (day, how, repo hash; no address, no account) only because you ran this command.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

from . import util
from .util import LpError

SITE = "https://logicpacks.io"
SSH = re.compile(r"^(?:ssh://)?git@github\.com[:/]([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
HTTPS = re.compile(r"^https?://(?:[^@/]+@)?github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")


def converter_url():
    return (os.environ.get("LP_CONVERTER") or util.config().get("converter") or "https://convert.logicpacks.io").rstrip("/")


def prompt_for(owner, repo):
    return "Use logicpacks.io to run %s/%s on my machine. Read %s/setup.md first." % (owner, repo, SITE)


def remote_of(root):
    r = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10)
    return r.stdout.strip() if r.returncode == 0 else ""


def parse_remote(url):
    base = os.environ.get("LP_GIT_BASE")
    if base and url.startswith(base.rstrip("/") + "/"):   # tests/mirrors
        rest = url[len(base.rstrip("/")) + 1:].strip("/")
        parts = rest.split("/")
        if len(parts) >= 2:
            return parts[0], re.sub(r"\.git$", "", parts[1])
    m = SSH.match(url) or HTTPS.match(url)
    return (m.group(1), m.group(2)) if m else (None, None)


def is_public(owner, repo):
    """Public = anyone can clone it without credentials (git ls-remote with no auth, no prompts)."""
    from .open import clone_url
    url = clone_url(owner, repo)
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/echo", GIT_CONFIG_NOSYSTEM="1")
    try:
        r = subprocess.run(["git", "-c", "credential.helper=", "ls-remote", "--heads", url], capture_output=True, text=True,
                           timeout=30, env=env)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _post(url, body, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "logicpacks-share-repo"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def draft(owner, repo):
    """Anonymous converter draft (POST /api/drafts). Returns the public part; the owner token is kept locally."""
    try:
        d = _post(converter_url() + "/api/drafts", {"repo": "github.com/%s/%s" % (owner, repo)})
    except (urllib.error.URLError, ValueError, OSError) as e:
        return {"ok": False, "error": "converter not reachable (%s); the link still works: it converts on first visit" % getattr(e, "reason", e)}
    tok = d.pop("owner_token", None)
    if tok:
        p = util.path("drafts.json")
        cur = util.load_json(p, {}) or {}
        cur["%s/%s" % (owner, repo)] = {"id": d.get("id"), "owner_token": tok, "sha": d.get("sha"), "at": util.now()}
        util.save_json(p, cur)
    return dict(d, ok=True)


def count(owner, repo, via):
    """Registry reshare counter: day + how + a hash of the repo name. Unsigned; no account, no address stored."""
    from . import client
    try:
        client.Registry(timeout=10).post("/v1/reshare", {"via": via, "repo_hash": hashlib.sha256(("%s/%s" % (owner, repo)).lower().encode()).hexdigest()[:16]},
                                         auth=False)
        return True
    except Exception:
        return False


def share_repo(path=".", via="cli"):
    from . import superskills
    root = superskills.find_root(path)
    rem = remote_of(root)
    owner, repo = parse_remote(rem) if rem else (None, None)
    has_pack = bool(superskills.manifest(root))
    skills = superskills.list_names(root) if has_pack else []
    out = {"root": root, "remote": bool(rem), "has_pack": has_pack, "skills": skills}
    if not owner:
        out.update(ok=False, public=False, link=None,
                   explain="This repo has no GitHub remote yet, so there is nothing to link to. Push it to GitHub (public), then run "
                           "`logicpacks share-repo` again: the link is logicpacks.io/<owner>/<repo>. Make the pack live in the repo "
                           "now with `logicpacks init --repo`; private parts are shared later with `logicpacks link`.")
        return out
    opened = util.load_json(os.path.join(root, ".logicpacks", ".run", "opened.json"), None) or {}
    if str(opened.get("ref") or "").lower() == ("repo:%s/%s" % (owner, repo)).lower():
        # this folder is a copy of someone else's repo, opened with `logicpacks open`: not the person's own to share
        out.update(ok=False, owner=owner, repo=repo, opened_copy=True, link=None,
                   explain="This folder is %s/%s, which you opened from someone else (logicpacks open). To share YOUR OWN repo "
                           "the same way, run `logicpacks share-repo` inside your repo's folder (or pass its path: logicpacks "
                           "share-repo ~/code/my-app). To send people this one, its own link is %s/%s/%s." % (owner, repo, SITE, owner, repo))
        return out
    public = is_public(owner, repo)
    out.update(owner=owner, repo=repo, public=public)
    if not public:
        out.update(ok=False, link=None,
                   explain="github.com/%s/%s is private (or not reachable without your login), so a public link would not open for "
                           "anyone else. Nothing was sent anywhere. Options: make it public; or keep it private and give people "
                           "access on GitHub, then `logicpacks open %s/%s` works for them; private parts: `logicpacks link`." % (owner, repo, owner, repo))
        return out
    link = "%s/%s/%s" % (SITE, owner, repo)
    d = draft(owner, repo)
    out.update(ok=True, link=link, prompt=prompt_for(owner, repo), draft={k: d.get(k) for k in ("ok", "id", "sha", "error") if d.get(k)},
               badge="[![Open in LogicPacks](%s/badge.svg)](%s)" % (SITE, link),
               cli="curl -fsSL %s/lp.sh | sh && logicpacks open %s/%s" % (SITE, owner, repo),
               next=([] if has_pack else ["`logicpacks init --repo` writes .logicpacks/ (run commands, services, demo data) so every "
                                          "agent that opens the repo runs it the same way"]) +
                    ([] if skills else ["`logicpacks skills scan` then `logicpacks skills gen <name> --flow <flow>`: Super Skills tell "
                                        "the next agent where each flow lives"]) +
                    ["Add the badge to your README so people find the link"])
    out["counted"] = count(owner, repo, via)
    return out


def cmd_share_repo(a):
    r = share_repo(a.path, via="cli")
    if a.json:
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 1
    if not r.get("ok"):
        print(r["explain"])
        return 1
    print("Your link:  %s" % r["link"])
    print("Give anyone (and their agent) this prompt, no account needed:\n\n  %s\n" % r["prompt"])
    print("Or in a terminal:  %s" % r["cli"])
    if not r["draft"].get("ok"):
        print("(%s)" % r["draft"].get("error"))
    print("\nREADME badge:\n  %s" % r["badge"])
    for n in r["next"]:
        print("- %s" % n)
    return 0


def add_parsers(sub):
    if "share-repo" in sub.choices:
        return
    x = sub.add_parser("share-repo", help="share your own repo the way you received one: a logicpacks.io/<owner>/<repo> link + one "
                                          "prompt (no account)")
    x.add_argument("path", nargs="?", default=".")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_share_repo)
