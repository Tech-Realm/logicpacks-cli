"""lpc.push and lpc.share: the same as `lpc push` and `lpc share`.

    lpc.push(".")                              # GitHub with your own gh/git sign-in; makes the repo (private) when it is missing
    lpc.push(".", repo="me/site", private=False, message="first version")
    lpc.share(".", role="viewer")              # a link to this folder's workspace for a friend (viewer or dev)

push never sends anything to LogicPacks: it runs your git and gh. A folder that is not a git repo yet becomes one (branch main).
Uncommitted changes are committed first (message=...). Files that look like secrets (.env, private keys) stop the push unless they are
in .gitignore: nothing is committed or pushed then.
"""
import fnmatch
import os
import re
import shutil
import subprocess

from ._base import Error, Info, mocked
from . import _lpc

SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "id_rsa", "id_ed25519", "id_ecdsa", "*.p12", "*.pfx", "credentials.json",
                "service-account*.json", ".npmrc", ".pyp?rc", ".netrc")     # .pyp?rc: PyPI's upload config
SECRET_OK = (".env.example", ".env.sample", ".env.template")
URLISH = re.compile(r"^(https?://|git@|ssh://|file://|/|\.{1,2}/|[A-Za-z]:\\)")
GH_NAME = re.compile(r"^(?:[A-Za-z0-9-]+/)?[A-Za-z0-9._-]+$")


def _git(root, *args, check=True, timeout=300):
    p = subprocess.run(["git"] + list(args), cwd=root, capture_output=True, text=True, timeout=timeout,
                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if check and p.returncode != 0:
        raise Error("git %s: %s" % (args[0], (p.stderr or p.stdout).strip()[-400:]))
    return p


def _gh(*args, check=True, timeout=120):
    if not shutil.which("gh"):
        raise Error("making a GitHub repo needs the GitHub CLI signed in as you: install https://cli.github.com, then `gh auth login` "
                    "(or give repo= an existing git URL)")
    p = subprocess.run(["gh"] + list(args), capture_output=True, text=True, timeout=timeout, env=dict(os.environ, GH_PROMPT_DISABLED="1"))
    if check and p.returncode != 0:
        raise Error("gh %s: %s" % (" ".join(args[:2]), (p.stderr or p.stdout).strip()[-400:]))
    return p


def secret_like(names):
    """The paths among `names` that look like secrets (by file name)."""
    out = []
    for n in names:
        b = os.path.basename(n)
        if b in SECRET_OK:
            continue
        if any(fnmatch.fnmatch(b, pat) for pat in SECRET_FILES):
            out.append(n)
    return out


def _github_url(remote):
    m = re.match(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$", remote or "")
    return ("https://github.com/" + m.group(1)) if m else None


def push(path=".", repo=None, private=True, message=None, branch=None):
    """Push the folder to GitHub (or any git remote). repo: "name", "owner/name" or a git URL; None: the folder's origin, else a new
    repo named after the folder. private: for a repo made here. Returns Info(url, remote, branch, commit, created, committed)."""
    root = os.path.realpath(os.path.expanduser(path or "."))
    if not os.path.isdir(root):
        raise Error("%s is not a folder" % path)
    if mocked():
        from . import _mock
        return _mock.push(root, repo, private, message)
    f = _lpc.impl("push", "push")
    if f:
        return Info(f(root, repo=repo, private=private, message=message))
    from ._adapters import ship_push
    r = ship_push(root, repo, private, message)          # M6's lpc push (lp/ship.py) when it is in this package
    if r is not None:
        return Info(url=r.get("url") or r.get("remote"), remote=r.get("remote"), branch=r.get("branch"), commit=(r.get("commit") or "")[:12],
                    created=bool(r.get("created")), committed=None, via="lpc")
    if not shutil.which("git"):
        raise Error("push needs git on this computer (https://git-scm.com)")
    if _git(root, "rev-parse", "--show-toplevel", check=False).returncode != 0:
        _git(root, "init", "-q")
        _git(root, "symbolic-ref", "HEAD", "refs/heads/" + (branch or "main"))
    st = _git(root, "status", "--porcelain", "-uall").stdout.splitlines()
    changed = [ln[3:].strip().strip('"') for ln in st if ln.strip()]
    committed = False
    if changed:
        bad = secret_like(changed)
        if bad:
            raise Error("these look like secrets and are not in .gitignore: %s. Add them to .gitignore (or remove them); nothing was "
                        "committed or pushed." % ", ".join(sorted(bad)[:10]))
        _git(root, "add", "-A")
        first = _git(root, "rev-parse", "--verify", "HEAD", check=False).returncode != 0
        p = _git(root, "commit", "-q", "-m", message or ("First commit" if first else "Update"), check=False)
        if p.returncode != 0:
            why = (p.stderr or p.stdout).strip()
            if "user.email" in why or "identity" in why.lower():
                raise Error("git does not know who you are yet: git config --global user.name \"Your Name\"; "
                            "git config --global user.email you@example.com. Nothing was pushed.")
            raise Error("git commit: %s" % why[-300:])
        committed = True
    if _git(root, "rev-parse", "--verify", "HEAD", check=False).returncode != 0:
        raise Error("nothing to push: the folder has no files yet")
    cur = branch or _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    origin = _git(root, "remote", "get-url", "origin", check=False)
    remote, created = origin.stdout.strip() if origin.returncode == 0 else None, False
    if repo and URLISH.match(repo):
        if remote and remote != repo:
            raise Error("origin is already %s; push there with repo=None, or change it with git remote set-url origin" % remote)
        if not remote:
            _git(root, "remote", "add", "origin", repo)
            remote = repo
    elif not remote:
        name = repo or re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(root)).strip("-") or "project"
        if not GH_NAME.match(name):
            raise Error("repo is \"name\", \"owner/name\" or a git URL")
        if _gh("repo", "view", name, "--json", "url", check=False).returncode != 0:
            _gh("repo", "create", name, "--private" if private else "--public", "--source", root, "--remote", "origin")
            created = True
        else:
            u = _gh("repo", "view", name, "--json", "url", "-q", ".url").stdout.strip()
            _git(root, "remote", "add", "origin", u + ".git")
        remote = _git(root, "remote", "get-url", "origin").stdout.strip()
    elif repo and _github_url(remote) and not _github_url(remote).lower().endswith("/" + repo.lower().split("/")[-1]):
        raise Error("origin is already %s; push there with repo=None" % remote)
    _git(root, "push", "-q", "-u", "origin", cur, timeout=900)
    sha = _git(root, "rev-parse", "HEAD").stdout.strip()
    return Info(url=_github_url(remote) or remote, remote=remote, branch=cur, commit=sha[:12], created=created, committed=committed)


def share(path=".", role="viewer", domain=None):
    """A link for a friend to this folder's workspace: role "viewer" (read along) or "dev" (edit; a shell only after you approve the
    join). The link is on LogicPacks' domain when its API answers, else a quick tunnel (and it says so); domain="app.you.com" uses your
    own Cloudflare. Returns Info(url, mode, role, note) with .stop()."""
    role = (role or "viewer").lower()
    if role not in ("viewer", "dev"):
        raise Error('role is "viewer" or "dev"')
    root = os.path.realpath(os.path.expanduser(path or "."))
    if not os.path.isdir(root):
        raise Error("%s is not a folder" % path)
    if mocked():
        from . import _mock
        return _mock.share(root, role, domain)
    f = _lpc.impl("share", "share")
    if not f:
        raise _lpc.not_yet("share", "Sharing a local workspace (lpc share)")
    from ._adapters import share_obj
    try:
        obj = f(root, role=role, domain=domain)
    except Exception as e:      # lp.lpc.share.ShareError / cloudflared.CfError: said plainly, as the SDK's Error
        if isinstance(e, Error):
            raise
        raise Error(str(e))
    d, h = share_obj(obj)
    return Shared(d, role=role, _stop=h)


class Shared(Info):
    """A share link: .url, .mode ("named": on LogicPacks' domain, "quick": a temporary tunnel, "domain": yours), .role, .note; .stop()."""

    def stop(self):
        h = self.get("_stop")
        if callable(h):
            h()
        self["state"] = "stopped"
        return self

    def __repr__(self):
        return "<share %s (%s, %s)%s>" % (self.get("url"), self.get("role"), self.get("mode"), (" " + self["note"]) if self.get("note") else "")
