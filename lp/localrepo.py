"""Private repos, all on this machine: clone with the user's own git/gh credentials and build the pack locally.

Nothing is sent to LogicPacks: not the source, not a token, not even the repo name (a repo that anonymous git cannot
see never reaches the converter). The summary is rules-only (no LLM); the user's own agent reads the code itself.
"""
import os
import re
import shutil
import subprocess

from .util import LpError

LP_FILES = {".env.lp", "lp-run.sh", "lp-mock.sh", "lp-run.cmd", "lp-mock.cmd", "LOGICPACKS.md"}
LP_DIRS = {".logicpacks", ".lp-mock"}


def _conv():
    try:
        from ._conv import analyze, packgen, secretx
    except ImportError:   # running from a source checkout without the generated copy
        from converter import analyze, packgen, secretx
    return analyze, packgen, secretx


def public_on_github(repo):
    """True when anonymous git can read the repo (public). Never uses the user's credentials."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false", SSH_ASKPASS="/bin/false", GCM_INTERACTIVE="never")
    try:
        r = subprocess.run(["git", "-c", "credential.helper=", "-c", "core.askPass=/bin/false", "ls-remote",
                            "https://github.com/%s.git" % repo, "HEAD"], capture_output=True, text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return True   # cannot tell: let the converter answer
    return r.returncode == 0 and bool(r.stdout.strip())


def clone(repo, root):
    """Clone with the user's own access: git (credential helper / SSH) first, then the GitHub CLI if installed."""
    if os.path.isdir(os.path.join(root, ".git")):
        return "existing clone"
    if os.path.exists(root) and os.listdir(root):
        raise LpError("%s exists and is not a git clone; pick another --dir" % root)
    tries = [["git", "-c", "core.symlinks=false", "clone", "--depth", "1", "https://github.com/%s.git" % repo, root]]
    if shutil.which("gh"):
        tries.append(["gh", "repo", "clone", repo, root, "--", "--depth", "1"])
    errs = []
    for cmd in tries:
        r = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        if r.returncode == 0:
            return cmd[0]
        errs.append("%s: %s" % (cmd[0], (r.stderr.strip().splitlines() or ["failed"])[-1][:200]))
        if os.path.isdir(root) and not os.listdir(root):
            os.rmdir(root)
    raise LpError("could not clone github.com/%s with your GitHub access (%s). It is private or does not exist: sign in with "
                  "`gh auth login` (or give git SSH/HTTPS access), or ask the owner for a GitHub invite." % (repo, "; ".join(errs)))


def _key_meta(an, name, a):
    e = (a.get("env") or {}).get(name) or {}
    svc = e.get("service") or an.service_for_env(name)
    S = an.SERVICE_BY_ID.get(svc) if svc else None
    return {"name": name, "required": bool(e.get("required")), "ci_only": bool(e.get("ci_only")), "service": svc,
            "family": (S[5] if S else None) or ("none" if S else "generic"), "hosts": list(S[4]) if S else [],
            "base_url_env": S[6] if S else None}


def bundle(repo, root):
    """The same bundle shape the converter serves for public repos, built here from the local clone (rules only, no LLM)."""
    an, packgen, secretx = _conv()
    walk0 = an.walk

    def walk(r):   # never analyze our own files
        ents, trunc = walk0(r)
        return [e for e in ents if e[0] not in LP_FILES and e[0].split("/")[0] not in LP_DIRS], trunc
    an.walk = walk
    try:
        res = an.analyze(root, repo.split("/")[1])
    finally:
        an.walk = walk0
    a = res["analysis"]
    for e in a["env"].values():   # example values: drop secret-looking ones, same as the server
        if e.get("example") and (secretx.contains("%s=%s" % (e["name"], e["example"])) or
                                 (e["kind"] == "secret" and not an.PLACEHOLDER_VAL.match(e["example"].strip()))):
            e["example"] = "[redacted]"
    sha = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip() or "local"
    slug = "gh-" + re.sub(r"[^a-z0-9]+", "-", repo.lower()).strip("-")[:50]
    snap = {"tree": res["tree"], "status": "ready", "llm_status": "skipped (private repo: analyzed locally, rules only)"}
    files = packgen.build({"id": "local", "repo": repo, "sha": sha, "slug": slug}, snap, a, {}, [], [])
    files.setdefault("core.md", "")
    files["core.md"] = ("> Private repo: analyzed on this machine (rules only, no LLM, nothing uploaded). Your agent can read "
                        "the code for purpose and design.\n\n") + files["core.md"]
    return {"status": "ready", "slug": slug, "repo": repo, "sha": sha, "access": "private repo (local analysis, nothing uploaded)",
            "files": [{"path": p, "content": t} for p, t in sorted(files.items())],
            "keys": [dict(_key_meta(an, n, a), mode="unset", status="bring your own or use the local mock")
                     for n, e in sorted(a["env"].items()) if e["kind"] == "secret"],
            "private_files": [], "published_pack": None, "llm_status": snap["llm_status"],
            "commands": a.get("commands"), "api_hosts": a.get("api_hosts"), "manifest": None, "local": True}
