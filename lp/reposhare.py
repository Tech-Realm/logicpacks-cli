"""`logicpacks repo share`: the owner of a PRIVATE repo shares its pack with devs, end-to-end encrypted.

Runs in the owner's clone. LogicPacks gets the repo name, key NAMES the owner holds, and LPE2 (AES-256-GCM) ciphertext of any notes or
files the owner chooses to add; never source it was not given, never a key value, never a GitHub token. Devs still need
GitHub access to the repo itself (a GitHub invite): each dev's lp clones it with their own access and analyzes it locally.
"""
import base64
import json
import os
import re
import subprocess
import urllib.parse

from . import addpack, e2e, util
from .util import LpError


def _repo_of(arg, root):
    m = re.search(r"github\.com[/:]([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+?)(?:\.git)?/?$", arg or "")
    if not m:
        r = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True)
        m = re.search(r"github\.com[/:]([A-Za-z0-9\-]+)/([A-Za-z0-9._\-]+?)(?:\.git)?/?$", r.stdout.strip())
    if not m:
        raise LpError("give github.com/<owner>/<repo>, or run this inside a clone whose origin is on GitHub")
    return "%s/%s" % (m.group(1), m.group(2))


def _owner(method, did, tok, sub, body=None):
    import urllib.error
    import urllib.request
    req = urllib.request.Request("%s/api/drafts/%s%s" % (addpack.converter_url(), did, sub), method=method,
                                 data=json.dumps(body or {}).encode() if method != "GET" else None,
                                 headers={"Content-Type": "application/json", "X-Owner-Token": tok, "User-Agent": "lp"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error")
        except Exception:
            msg = e.reason
        raise LpError("converter %s %s: %s %s" % (method, sub or "/", e.code, msg))


def share(arg=None, root=".", paths=(), env_files=(), keys=(), to=(), code=False, details=None, code_hours=72):
    from . import handover, localrepo, vault
    root = os.path.abspath(os.path.expanduser(root))
    repo = _repo_of(arg, root)
    sp = util.path("shared-repos", repo.replace("/", "__") + ".json")
    st = util.load_json(sp, {}) or {}
    if not st:
        d = addpack._req("POST", "/api/drafts", {"repo": repo, "local": True}, signed=False)
        st = {"repo": repo, "id": d["id"], "owner_token": d["owner_token"], "slug": d["slug"],
              "ck": base64.urlsafe_b64encode(os.urandom(32)).decode()}   # the content key never leaves this machine
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        util.write_private(sp, json.dumps(st, indent=1))
    did, tok = st["id"], st["owner_token"]
    ck = base64.urlsafe_b64decode(st["ck"])
    try:
        mine = set(vault.Vault().meta())
    except Exception:
        mine = set()
    held = sorted(set(keys) | ({k["name"] for k in localrepo.bundle(repo, root)["keys"]} & mine)
                  if os.path.isdir(os.path.join(root, ".git")) else set(keys))
    for n in held:   # names only: "held on the owner's machine"
        _owner("POST", did, tok, "/keys/" + n, {"mode": "local"})
    sent = None
    if paths or env_files or details or keys:
        url = _owner("POST", did, tok, "/handover")["url"]
        link = url + "#k=" + base64.urlsafe_b64encode(ck).decode().rstrip("=")
        cwd = os.getcwd()
        try:
            os.chdir(root)
            sent = handover.push(link, list(paths), list(env_files), details, list(keys), done=False)
        finally:
            os.chdir(cwd)
    grants, share_cmds = [], []
    for h in to:
        h = h.lstrip("@").lower()
        pk = addpack._req("GET", "/api/users/%s/pubkey" % urllib.parse.quote(h), signed=False)["pubkeys"][0]
        from . import client
        wrapped = base64.b64encode(e2e.wrap_to(client.b64d(pk), ck)).decode()
        g = _owner("POST", did, tok, "/grants", {"handle": h, "wrapped": wrapped})["grant"]
        grants.append(h)
        share_cmds += g.get("share_keys") or []
    out_code = None
    if code:
        c = e2e.new_code()
        _owner("POST", did, tok, "/codes", {"code_id": e2e.code_id(c), "single_use": True, "ttl_hours": code_hours,
                                           "wrapped": base64.b64encode(e2e.encrypt(e2e.code_key(c), ck)).decode()})
        out_code = c
    return {"repo": repo, "slug": st["slug"], "keys_held_by_you": held, "sent": sent, "granted": grants, "code": out_code,
            "share_keys": share_cmds,
            "dev_runs": "uvx logicpacks@latest add %s --clone" % (out_code or "github.com/" + repo),
            "github_access": "devs also need GitHub access to %s: gh api -X PUT repos/%s/collaborators/<their-github-user> "
                             "-f permission=push (or `logicpacks invite` when your lp has it)" % (repo, repo),
            "stored_on_logicpacks": "repo name, key names, ciphertext; never source you did not add, key values or GitHub tokens"}


def cmd_repo(a):
    paths = list(a.paths or [])
    if a.repo and "github.com" not in a.repo:   # `logicpacks repo share notes.md`: a path, not a repo
        paths.insert(0, a.repo)
        a.repo = None
    r = share(a.repo, a.dir, paths, a.env or [], a.key or [], a.to or [], a.code, a.details)
    if a.json:
        print(json.dumps(r, indent=2))
        return 0
    print("Shared the pack for private github.com/%s (end-to-end encrypted)" % r["repo"])
    if r["sent"]:
        print("  sent %d encrypted file(s), %d key name(s)" % (len(r["sent"]["files"]), len(r["sent"]["keys"])))
    for h in r["granted"]:
        print("  granted @%s" % h)
    if r["code"]:
        print("  pack code (single use, give it to the dev privately): %s" % r["code"])
    for c in r["share_keys"]:
        print("  share a key for use (value stays here): %s" % c)
    print("Dev runs: %s" % r["dev_runs"])
    print("GitHub: %s" % r["github_access"])
    return 0
