""""Edit this app": the Edit button an owner adds to an app, and `logicpacks remix` for someone who wants their own flavour.

remix github.com/<o>/<r>:
  1. licence check (GitHub API through the user's own gh, else anonymous): open, share-alike, or "ask the owner"
  2. fork to the user's GitHub with THEIR gh login, on this machine (LogicPacks never holds a GitHub token)
  3. clone the fork, add the original as `upstream`, build the pack (`logicpacks add --clone`: local stateful mocks for
     every key the user does not have)
  4. credit: a "Remixed from <o>/<r>" block with a link back and the flavour's own Edit button in README.md, committed
     (and pushed to the fork when the licence is open)
The original owner's keys are never part of a remix: live services use the remixer's OWN keys (`logicpacks key add NAME`).
Nothing here is tracked: the button is a plain link + a static image; the remix count is GitHub's own fork count.
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request

from .util import LpError

SITE = os.environ.get("LP_SITE", "https://logicpacks.io").rstrip("/")
BADGE = SITE + "/badge/edit.svg"
REF = re.compile(r"^(?:https?://)?(?:www\.)?(?:logicpacks\.io/(?:github\.com/)?|github\.com/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
                 r"([A-Za-z0-9._-]{1,100}?)(?:\.git)?(?:/edit(?:\.md)?)?/?(?:[?#].*)?$")
MARK_A, MARK_B = "<!-- logicpacks:remix -->", "<!-- /logicpacks:remix -->"

# SPDX ids. Open: fork, change, share your flavour (keep the copyright notice). Share-alike: same, but the flavour keeps the
# licence and its source stays open. Anything else (no licence, NOASSERTION, source-available, non-commercial): ask the owner.
OPEN = {"MIT", "MIT-0", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "BSD-3-Clause-Clear", "ISC", "0BSD", "Unlicense", "CC0-1.0",
        "Zlib", "BSL-1.0", "WTFPL", "PostgreSQL", "UPL-1.0", "CC-BY-4.0", "Python-2.0", "NCSA", "X11", "Artistic-2.0"}
SHARE_ALIKE = {"GPL-2.0", "GPL-3.0", "AGPL-3.0", "LGPL-2.1", "LGPL-3.0", "MPL-2.0", "EPL-1.0", "EPL-2.0", "EUPL-1.2", "CC-BY-SA-4.0",
               "OSL-3.0", "GPL-2.0-only", "GPL-3.0-only", "AGPL-3.0-only", "LGPL-2.1-only", "LGPL-3.0-only", "GPL-2.0-or-later",
               "GPL-3.0-or-later", "AGPL-3.0-or-later", "LGPL-2.1-or-later", "LGPL-3.0-or-later"}
KEYS_RULE = ("The original owner's keys are never part of a remix. Your flavour runs on local stateful mocks; for live services "
             "use your OWN keys: `logicpacks key add NAME` (hidden prompt, stays in your local vault), then re-run "
             "`logicpacks add github.com/<you>/<repo> --clone` in the folder.")
LIVE = ("Put your flavour live: host it "
        "anywhere (Vercel, Netlify, Fly, Render, Railway, your own server): the pack's deploy playbook is in "
        ".logicpacks/pack/playbooks/deploy.md, with your own keys set on that host.")


def licence(spdx):
    """{'spdx', 'kind': open|share-alike|ask, 'say'} for an SPDX id (None = no licence file)."""
    s = (spdx or "").strip()
    if s in OPEN:
        return {"spdx": s, "kind": "open", "say": "%s: you may fork, change and share your flavour; keep the copyright notice and licence." % s}
    if s in SHARE_ALIKE:
        return {"spdx": s, "kind": "share-alike",
                "say": "%s: you may fork and change it; a flavour you share keeps the %s licence and its source stays open." % (s, s)}
    if not s:
        return {"spdx": None, "kind": "ask", "say": "No licence: the code is public to read, but the owner has not allowed copies or changes. "
                                                    "Ask the owner before you publish a flavour."}
    return {"spdx": s, "kind": "ask", "say": "%s is not a standard open-source licence here: read it, and ask the owner before you "
                                             "publish a flavour." % s}


def parse(ref):
    m = REF.match((ref or "").strip())
    if not m:
        raise LpError("give github.com/<owner>/<repo>, <owner>/<repo> or a logicpacks.io/<owner>/<repo> link")
    return m.group(1), m.group(2)


def edit_url(owner, repo):
    return "%s/%s/%s/edit" % (SITE, owner, repo)


def snippets(owner, repo):
    """The Edit button for an app: README badge, HTML for a live app's footer (a link + a static image: no script, no cookies,
    no tracking; referrerpolicy keeps the page URL private) and a text-only link that loads nothing from LogicPacks."""
    u = edit_url(owner, repo)
    return {"edit_url": u, "image": BADGE,
            "markdown": "[![Edit this app](%s)](%s)" % (BADGE, u),
            "html": '<a href="%s" target="_blank" rel="noopener"><img src="%s" alt="Edit this app" height="20" '
                    'referrerpolicy="no-referrer" loading="lazy"></a>' % (u, BADGE),
            "text_link": '<a href="%s" target="_blank" rel="noopener">Edit this app</a>' % u}


# ------------------------------------------------------------------ GitHub (the user's own gh, never a LogicPacks token)
def _gh(args, timeout=120, check=True):
    if not shutil.which("gh"):
        raise LpError("remix needs the GitHub CLI signed in as you: install https://cli.github.com, then `gh auth login`")
    p = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=timeout, env=dict(os.environ, GH_PROMPT_DISABLED="1"))
    if check and p.returncode != 0:
        raise LpError("gh %s: %s" % (" ".join(args[:3]), (p.stderr or p.stdout).strip()[-400:]))
    return p


def repo_meta(owner, repo):
    """licence, forks, default branch, fork parent. gh (the user's auth) first, then anonymous api.github.com."""
    d = None
    if shutil.which("gh"):
        p = _gh(["api", "repos/%s/%s" % (owner, repo)], timeout=30, check=False)
        if p.returncode == 0:
            try:
                d = json.loads(p.stdout)
            except ValueError:
                d = None
    if d is None:
        try:
            req = urllib.request.Request("https://api.github.com/repos/%s/%s" % (owner, repo),
                                         headers={"User-Agent": "logicpacks-remix", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise LpError("github.com/%s/%s is private or does not exist (sign in with `gh auth login` if you have access)" % (owner, repo))
            raise LpError("GitHub API: %s" % e)
        except Exception as e:
            raise LpError("GitHub API unreachable: %s" % e)
    return {"repo": d.get("full_name") or "%s/%s" % (owner, repo), "private": bool(d.get("private")),
            "licence": licence((d.get("license") or {}).get("spdx_id") if (d.get("license") or {}).get("spdx_id") != "NOASSERTION"
                               else (d.get("license") or {}).get("name")),
            "forks": d.get("forks_count"), "default_branch": d.get("default_branch") or "main",
            "parent": (d.get("parent") or {}).get("full_name"), "description": d.get("description")}


def gh_login():
    return _gh(["api", "user", "--jq", ".login"], timeout=30).stdout.strip()


def fork(owner, repo, name=None):
    """Fork with the user's gh. GitHub's fork API returns the user's existing fork when there is one (its name is kept: unlike
    `gh repo fork --fork-name`, nothing is renamed). Returns (login, '<login>/<name>') once GitHub serves it."""
    me = gh_login()
    args = ["api", "-X", "POST", "repos/%s/%s/forks" % (owner, repo), "-F", "default_branch_only=true"]
    if name:
        args += ["-f", "name=%s" % name]
    p = _gh(args, timeout=180, check=False)
    try:
        d = json.loads(p.stdout or "{}")
    except ValueError:
        d = {}
    full = d.get("full_name")
    if p.returncode != 0 or not full:
        raise LpError("could not fork %s/%s to @%s: %s" % (owner, repo, me, (d.get("message") or p.stderr or p.stdout).strip()[-400:]))
    for _ in range(30):   # GitHub creates forks asynchronously
        if _gh(["api", "repos/%s" % full, "--jq", ".full_name"], timeout=30, check=False).returncode == 0:
            return me, full
        time.sleep(2)
    raise LpError("GitHub has not finished creating %s yet; run the same remix command again in a minute" % full)


def _git(root, *args, check=True):
    p = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if check and p.returncode != 0:
        raise LpError("git %s: %s" % (args[0], (p.stderr or p.stdout).strip()[-400:]))
    return p.stdout.strip()


def clone_fork(full, upstream, dest):
    if os.path.isdir(os.path.join(dest, ".git")):
        return "existing clone"
    if os.path.exists(dest) and os.listdir(dest):
        raise LpError("%s exists and is not a git clone; pick another --dir" % dest)
    _gh(["repo", "clone", full, dest, "--", "--depth", "50"], timeout=600)
    if upstream.lower() != full.lower() and "upstream" not in _git(dest, "remote").split():
        _git(dest, "remote", "add", "upstream", "https://github.com/%s.git" % upstream)
    return "gh"


# ------------------------------------------------------------------ credit
def credit_block(owner, repo, fork_full, chain=()):
    fo, fr = fork_full.split("/", 1)
    s = snippets(fo, fr)
    lines = [MARK_A, s["markdown"], "",
             "Remixed from [%s/%s](https://github.com/%s/%s) ([original on LogicPacks](%s/%s/%s)). Make your own flavour: %s" % (
                 owner, repo, owner, repo, SITE, owner, repo, s["edit_url"])]
    for c in chain:
        lines.append("Earlier: " + c)
    lines.append(MARK_B)
    return "\n".join(lines)


def add_credit(root, owner, repo, fork_full):
    """Put (or refresh) the credit block in README.md, right under the first heading. Keeps an earlier remix line as 'Earlier:'.
    Rewrites the original's own Edit button to point at this flavour."""
    names = [n for n in os.listdir(root) if re.fullmatch(r"readme(\.md|\.markdown)?", n, re.I)]
    path = os.path.join(root, names[0] if names else "README.md")
    txt = "# %s\n" % fork_full.split("/")[1]
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            txt = f.read()
    chain = []
    m = re.search(re.escape(MARK_A) + r"(.*?)" + re.escape(MARK_B) + r"\n?", txt, re.S)
    if m:
        for ln in m.group(1).splitlines():
            ln = ln.strip()
            if ln.startswith("Remixed from "):
                chain.append(ln.split(" Make your own flavour:")[0][len("Remixed from "):].strip())
            elif ln.startswith("Earlier: "):
                chain.append(ln[len("Earlier: "):])
        if any(("%s/%s" % (owner, repo)).lower() in c.lower() for c in chain[:1]) and fork_full.lower() in m.group(1).lower():
            return path, False   # already credited for this fork
        txt = txt[:m.start()] + txt[m.end():]
    chain = [c for c in chain if ("[%s/%s]" % (owner, repo)).lower() not in c.lower()]
    fo, fr = fork_full.split("/", 1)
    txt = re.sub(r"%s/%s/%s/edit\b" % (re.escape(SITE), re.escape(owner), re.escape(repo)), edit_url(fo, fr), txt)
    block = credit_block(owner, repo, fork_full, chain) + "\n"
    h = re.search(r"^#[^#].*\n|^.+\n=+\n", txt, re.M)
    if h and h.start() < 400:
        txt = txt[:h.end()] + "\n" + block + txt[h.end():]
    else:
        txt = block + "\n" + txt
    with open(path, "w", encoding="utf-8") as f:
        f.write(txt)
    return path, True


# ------------------------------------------------------------------ remix
def remix(ref, dest=None, name=None, push=None, fork_it=True, out=print):
    from . import addpack
    owner, repo = parse(ref)
    meta = repo_meta(owner, repo)
    owner, repo = meta["repo"].split("/", 1)
    lic = meta["licence"]
    res = {"original": "%s/%s" % (owner, repo), "licence": lic, "remixes_before": meta["forks"], "keys_rule": KEYS_RULE, "go_live": LIVE}
    if lic["kind"] == "ask":
        out("WARNING: %s" % lic["say"])
    me = None
    if fork_it:
        me = gh_login()
        if me.lower() == owner.lower():
            fork_it = False
            out("This is your own app: editing it directly (no fork).")
    if fork_it:
        out("Forking %s/%s to @%s with your own gh login..." % (owner, repo, me))
        me, full = fork(owner, repo, name)
        if name and full.split("/", 1)[1].lower() != name.lower():
            out("You already have a fork of %s/%s: %s (kept as is)." % (owner, repo, full))
    else:
        full = "%s/%s" % (owner, repo)
    root = os.path.abspath(os.path.expanduser(dest or full.split("/")[1]))
    out("Cloning %s into %s..." % (full, root))
    clone_fork(full, "%s/%s" % (owner, repo), root)
    out("Building the pack (local stateful mocks for keys you do not have)...")
    # the pack is built from the ORIGINAL (same code, cached per commit at the converter); the clone is your fork
    pk = addpack.add("github.com/%s/%s" % (owner, repo), root, clone=True)
    res.update(fork=full, path=root, upstream="https://github.com/%s/%s" % (owner, repo), pack=pk["slug"],
               keys=pk["keys"], run=pk["run"], mock=pk["mock"], edit_button=snippets(*full.split("/", 1)))
    if full.lower() != ("%s/%s" % (owner, repo)).lower():
        path, changed = add_credit(root, owner, repo, full)
        res["credit_file"] = path
        committed = False
        if changed:
            _git(root, "add", os.path.relpath(path, root))
            if _git(root, "diff", "--cached", "--name-only"):
                _git(root, "commit", "-q", "-m", "Remixed from %s/%s" % (owner, repo), "-m",
                     "Original: https://github.com/%s/%s . Edit button: %s" % (owner, repo, edit_url(*full.split("/", 1))))
                committed = True
        res["credit_committed"] = committed
        if push is None:
            push = lic["kind"] != "ask"
        res["pushed"] = False
        if push and committed:
            _git(root, "push", "-q", "origin", "HEAD")
            res["pushed"] = True
        elif committed:
            res["push_later"] = "cd %s && git push origin HEAD   (only once the owner says yes)" % root if lic["kind"] == "ask" else \
                "cd %s && git push origin HEAD" % root
    res["next"] = ["cd %s" % root] + (["%s &" % pk["mock"]] if pk["mock"] else []) + [
        "%s <the dev command in LOGICPACKS.md>" % pk["run"],
        "ask your agent for the change you want (it reads LOGICPACKS.md and .logicpacks/pack/)",
        "git push, then share %s" % edit_url(*full.split("/", 1))]
    return res


def cmd_remix(a):
    res = remix(a.repo, a.dir, a.name, push=(False if a.no_push else True if a.push else None), fork_it=not a.no_fork, out=(lambda *_: None) if a.json else print)
    if a.json:
        print(json.dumps(res, indent=2))
        return 0
    print("\nYour flavour: https://github.com/%s  (folder %s)" % (res["fork"], res["path"]))
    print("Licence: %s" % res["licence"]["say"])
    for k in res["keys"]:
        print("  key %-28s %s" % (k["name"], k["status"]))
    print("\n" + KEYS_RULE)
    if res.get("credit_file"):
        print("Credit: 'Remixed from %s' + your own Edit button in %s (%s)." % (
            res["original"], os.path.basename(res["credit_file"]), "pushed" if res.get("pushed") else
            ("committed; " + res["push_later"]) if res.get("push_later") else "already there"))
    print("\nNext:\n  " + "\n  ".join(res["next"]))
    print("\n" + LIVE)
    return 0


def cmd_edit_button(a):
    if a.repo:
        o, r = parse(a.repo)
    else:
        from .repo import git_remote
        o, r, _ = git_remote(os.path.abspath(a.dir))
        if not o:
            raise LpError("no GitHub remote here; pass --repo owner/name")
    s = snippets(o, r)
    if a.json:
        print(json.dumps(s, indent=2))
        return 0
    print("Edit this app: %s\n\nREADME (markdown):\n  %s\n\nWeb app footer (HTML; a link and a static image, no script, no cookies, no tracking):\n  %s\n\n"
          "Text only (loads nothing from LogicPacks):\n  %s" % (s["edit_url"], s["markdown"], s["html"], s["text_link"]))
    return 0


def add_parsers(sub):
    x = sub.add_parser("remix", help="make your own flavour of an app: fork (your gh), clone, pack on local mocks, credit line")
    x.add_argument("repo", help="github.com/<owner>/<repo> (or logicpacks.io/<owner>/<repo>/edit)")
    x.add_argument("--dir", help="folder for the clone (default: ./<repo>)")
    x.add_argument("--name", help="name for your fork (default: the original name)")
    x.add_argument("--push", action="store_true", help="push the credit commit even when the licence says ask the owner")
    x.add_argument("--no-push", action="store_true", help="commit the credit line but do not push it to your fork")
    x.add_argument("--no-fork", action="store_true", help="clone the original only (nothing on your GitHub)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_remix)
    x = sub.add_parser("edit-button", help="'Edit this app' button for your app: README badge + footer HTML")
    x.add_argument("--repo", help="owner/name (default: this folder's GitHub remote)")
    x.add_argument("--dir", default=".")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_edit_button)


# ------------------------------------------------------------------ MCP (local)
MCP_TOOLS = [
    {"name": "remix_app", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True, "title": "Remix an app"},
     "description": "Make the user's own flavour of an app (\"Edit this app\"): fork github.com/<owner>/<repo> to the user's GitHub "
                    "with their own gh login on this machine, clone it, build the pack with local stateful mocks for every key, "
                    "and add a 'Remixed from <owner>/<repo>' credit line with the flavour's own Edit button. The original owner's "
                    "keys are never shared; live services use the user's own keys. Returns the licence (warns when there is none: "
                    "ask the owner before publishing), the folder and the run commands. Ask the user before calling (it creates a "
                    "fork on their GitHub). fork=false only clones.",
     "inputSchema": {"type": "object", "required": ["repo"], "properties": {
         "repo": {"type": "string", "description": "github.com/<owner>/<repo>, owner/repo or a logicpacks.io link"},
         "dir": {"type": "string"}, "name": {"type": "string", "description": "fork name (default: the original's)"},
         "push": {"type": "boolean", "description": "push the credit commit to the fork (default: yes when the licence is open)"},
         "fork": {"type": "boolean"}}}},
    {"name": "edit_button", "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "title": "Edit button snippets"},
     "description": "The 'Edit this app' button for a repo: README markdown, footer HTML (link + static image, no tracking) and a "
                    "text-only link, all pointing at logicpacks.io/<owner>/<repo>/edit.",
     "inputSchema": {"type": "object", "required": ["repo"], "properties": {"repo": {"type": "string"}}}},
]


def mcp_handlers(M):
    def rmx(a):
        args = ["remix", a["repo"]]
        if a.get("dir"):
            args += ["--dir", a["dir"]]
        if a.get("name"):
            args += ["--name", a["name"]]
        if a.get("push") is False:
            args.append("--no-push")
        elif a.get("push") is True:
            args.append("--push")
        if a.get("fork") is False:
            args.append("--no-fork")
        return M._json(args)

    def btn(a):
        return snippets(*parse(a["repo"]))
    return {"remix_app": rmx, "edit_button": btn}
