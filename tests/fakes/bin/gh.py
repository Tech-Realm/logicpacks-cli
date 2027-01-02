#!/usr/bin/env python3
"""A fake GitHub CLI `gh` for tests, put first on PATH by tests/fakes/bins.py fake_bins().

Built on tests/fakegh.py's conventions: `gh api` prints the JSON body (with --include: status line, headers, blank line, body),
errors print the body and "gh: <Reason> (HTTP nnn)" on stderr with exit 1. Routes this fake does not know are handed to
tests/fakegh.py when $FAKEGH_STATE is set (its invitations/collaborators/protection model), else 404.

  gh --version
  gh auth status | token | login [--with-token|--web] | logout | setup-git
  gh api user [--jq .login] | users/X | repos/O/R | -X POST user/repos | orgs/O/repos | repos/O/R/forks | -X DELETE repos/O/R
  gh repo view [O/R] [--json f1,f2] [--jq expr]   (no repo: the cwd's git remote "origin")
  gh repo create NAME --public|--private [--source DIR [--remote origin] [--push]] [--description D] [--clone]
  gh repo clone O/R [DIR] [-- git flags]
  gh repo delete O/R --yes
  gh repo list [OWNER] [--json name,...]
Repos are real bare git repos under $FAKE_BINS_DIR/remotes/github.com/O/R.git; fake_bins() maps https://github.com/ and
git@github.com: there (git url.insteadOf in the environment), so `git push` / `git clone` of github.com URLs really work.
Signed in = state.json["gh"]["logged_in"] (scenario, changed by login/logout) or GH_TOKEN/GITHUB_TOKEN in the environment.
Scenario keys: gh_user, gh_token, gh_orgs, gh_users, gh_scopes.
"""
import json
import os
import random
import re
import shutil
import subprocess
import sys

import _fakecommon as C

VERSION = "2.83.0"
FULL = []
HERE = os.path.dirname(os.path.abspath(__file__))
REASONS = {200: "OK", 201: "Created", 202: "Accepted", 204: "No Content", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           422: "Unprocessable Entity"}
NEED_AUTH = ("To get started with GitHub CLI, please run:  gh auth login\n"
             "Alternatively, populate the GH_TOKEN environment variable with a GitHub API authentication token.")
JSON_FIELDS = ("name", "nameWithOwner", "owner", "url", "sshUrl", "isPrivate", "visibility", "defaultBranchRef", "description",
               "licenseInfo", "isFork", "parent", "id", "createdAt", "pushedAt")


def user():
    return C.scen("gh_user", "lpqa-fake")


def env_token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")


def logged_in():
    return bool(env_token()) or bool(C.load().get("gh", {}).get("logged_in"))


def remote_path(full):
    o, r = full.split("/", 1)
    return os.path.join(C.fake_dir(), "remotes", "github.com", o, r + ".git")


def repos():
    return C.load().get("gh", {}).get("repos", {})


def find(full):
    for k, v in repos().items():
        if k.lower() == full.lower():
            return k, v
    return None, None


def git(*args, cwd=None, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        C.say("git %s: %s" % (args[0], (p.stderr or p.stdout).strip()), err=True)
        sys.exit(1)
    return p


def make_repo(full, private=False, description=None, parent=None, license=None, branch="main"):
    p = remote_path(full)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if parent and os.path.isdir(remote_path(parent)):
        git("clone", "--bare", "-q", remote_path(parent), p)
    elif not os.path.isdir(p):
        git("init", "--bare", "-q", "-b", branch, p)
    meta = {"full_name": full, "private": bool(private), "description": description, "default_branch": branch,
            "license": license, "forks_count": 0, "parent": parent, "id": random.randint(10 ** 8, 10 ** 9)}

    def add(st):
        g = st.setdefault("gh", {}).setdefault("repos", {})
        g[full] = meta
        if parent and parent in g:
            g[parent]["forks_count"] = g[parent].get("forks_count", 0) + 1
    C.update(add)
    return meta


def rest(full, m):
    o, r = full.split("/", 1)
    lic = m.get("license")
    if isinstance(lic, str):
        lic = {"spdx_id": lic, "name": lic, "key": lic.lower()}
    d = {"id": m.get("id"), "name": r, "full_name": full, "owner": {"login": o, "type": "Organization" if o in orgs() else "User"},
         "private": m["private"], "visibility": "private" if m["private"] else "public", "default_branch": m.get("default_branch", "main"),
         "description": m.get("description"), "license": lic, "forks_count": m.get("forks_count", 0), "fork": bool(m.get("parent")),
         "html_url": "https://github.com/" + full, "clone_url": "https://github.com/%s.git" % full, "ssh_url": "git@github.com:%s.git" % full,
         "permissions": {"admin": o == user() or o in orgs(), "push": o == user() or o in orgs(), "pull": True}}
    if m.get("parent"):
        d["parent"] = {"full_name": m["parent"]}
    return d


def orgs():
    return C.scen("gh_orgs", ["lpqa-org"])


JQ_OK = re.compile(r"\.|(?:\.[A-Za-z_][A-Za-z0-9_]*|\.?\[\d*\])+")


class JqUnsupported(ValueError):
    pass


def jq_check(expr):
    """Raise JqUnsupported for anything outside the subset jq() implements (pipes, select, map, ...), so a test that needs
    more fails loudly instead of getting null."""
    e = (expr or "").strip()
    if not JQ_OK.fullmatch(e) or not e.startswith("."):
        raise JqUnsupported(expr)


def jq_fail(expr):
    C.say("fake gh: --jq %r is outside what this fake supports (only paths: ., .a.b, .[0], .[], .a[].b); extend "
          "tests/fakes/bin/gh.py jq() if a test needs more" % expr, err=True)
    return 3


def jq(data, expr):
    """The small part of jq lp uses: .a.b, .[0], .a[], .[].name, '.' (strings print raw, like gh)."""
    jq_check(expr)
    vals = [data]
    for tok in re.findall(r"\.[A-Za-z_][A-Za-z0-9_]*|\[\d*\]", expr.strip()):
        nxt = []
        for v in vals:
            if tok == "[]":
                nxt.extend(v if isinstance(v, list) else list((v or {}).values()))
            elif tok.startswith("["):
                i = int(tok[1:-1])
                nxt.append(v[i] if isinstance(v, list) and i < len(v) else None)
            else:
                nxt.append(v.get(tok[1:]) if isinstance(v, dict) else None)
        vals = nxt
    out = []
    for v in vals:
        out.append(v if isinstance(v, str) else json.dumps(v))
    return "\n".join(out)


# ------------------------------------------------------------------ gh api
def api_out(code, body, include, jqexpr):
    if include:
        sys.stdout.flush()   # bytes: a text stdout on Windows would turn each \r\n into \r\r\n (real gh writes plain CRLF)
        sys.stdout.buffer.write(("HTTP/2.0 %d %s\r\nContent-Type: application/json; charset=utf-8\r\n\r\n" % (code, REASONS.get(code, ""))).encode())
        sys.stdout.buffer.flush()
    if body is not None:
        sys.stdout.write(jq(body, jqexpr) + "\n" if jqexpr and code < 400 else json.dumps(body))
    sys.stdout.flush()
    if code >= 400:
        C.say("gh: %s (HTTP %d)" % (body.get("message") if isinstance(body, dict) and body.get("message") else REASONS.get(code), code), err=True)
        return 1
    return 0


def typed(v):
    if v in ("true", "false"):
        return v == "true"
    if v == "null":
        return None
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


API_VALUE_FLAGS = ("-X", "--method", "-H", "--header", "--hostname", "--cache", "-p", "--preview", "-f", "--raw-field", "-F",
                   "--field", "--input", "--jq", "-q", "-t", "--template")


def api(argv):
    method, path, fields, body, include, jqexpr = None, None, {}, None, False, None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in API_VALUE_FLAGS and i + 1 >= len(argv):   # cobra's message, exit 1
            C.log("gh", FULL, event="api_usage_error")
            C.say("flag needs an argument: %s" % ("'%s' in %s" % (a[1], a) if len(a) == 2 else "--" + a.lstrip("-")), err=True)
            return 1
        if a in ("-X", "--method"):
            method = argv[i + 1].upper()
            i += 2
        elif a in ("-H", "--header", "--hostname", "--cache", "-p", "--preview"):
            i += 2
        elif a in ("-f", "--raw-field", "-F", "--field"):
            if "=" not in argv[i + 1]:   # real gh: parseField's error, exit 1
                C.log("gh", FULL, event="api_usage_error")
                C.say("field %s requires a value separated by an '=' sign" % json.dumps(argv[i + 1]), err=True)
                return 1
            k, v = argv[i + 1].split("=", 1)
            fields[k] = v if a in ("-f", "--raw-field") else typed(v)
            i += 2
        elif a == "--input":
            src = argv[i + 1]
            txt = sys.stdin.read() if src == "-" else open(src, encoding="utf-8").read()
            body = json.loads(txt or "null")
            i += 2
        elif a in ("--include", "-i"):
            include = True
            i += 1
        elif a in ("--jq", "-q"):
            jqexpr = argv[i + 1]
            try:
                jq_check(jqexpr)
            except JqUnsupported:
                C.log("gh", FULL, event="api_usage_error")
                return jq_fail(jqexpr)
            i += 2
        elif a in ("-t", "--template"):
            C.log("gh", FULL, event="api_usage_error")
            C.say("fake gh: --template is not supported by this fake", err=True)
            return 3
        elif a in ("--paginate", "--silent", "--verbose", "--slurp"):
            i += 1
        else:
            path = a
            i += 1
    method = method or ("POST" if fields or body is not None else "GET")
    C.log("gh", FULL, event="api", method=method, path=path, fields=sorted(fields))
    if not logged_in():
        C.say(NEED_AUTH, err=True)
        return 4
    p = (path or "").strip("/").split("?")[0].split("/")
    data = dict(fields, **(body or {})) if isinstance(body, dict) or body is None else fields
    if p == ["user"] and method == "GET":
        return api_out(200, {"login": user(), "id": 1000001, "name": "QA Fake", "type": "User", "html_url": "https://github.com/" + user()},
                       include, jqexpr)
    if p[0] == "users" and len(p) == 2 and method == "GET":
        known = [user().lower()] + [u.lower() for u in C.scen("gh_users", [])] + [o.lower() for o in orgs()]
        if p[1].lower() in known:
            return api_out(200, {"login": p[1], "type": "Organization" if p[1] in orgs() else "User"}, include, jqexpr)
    if (p == ["user", "repos"] or (p[0] == "orgs" and len(p) == 3 and p[2] == "repos")) and method == "POST":
        owner = user() if p[0] == "user" else p[1]
        if owner != user() and owner not in orgs():
            return api_out(404, {"message": "Not Found"}, include, jqexpr)
        full = "%s/%s" % (owner, data.get("name"))
        if find(full)[0]:
            return api_out(422, {"message": "Repository creation failed.", "errors": [{"message": "name already exists on this account"}]},
                           include, jqexpr)
        m = make_repo(full, private=bool(data.get("private")), description=data.get("description"))
        return api_out(201, rest(full, m), include, jqexpr)
    if p[0] == "repos" and len(p) >= 3:
        full, m = find("%s/%s" % (p[1], p[2]))
        if m is not None:
            if len(p) == 3 and method == "GET":
                return api_out(200, rest(full, m), include, jqexpr)
            if len(p) == 3 and method == "DELETE":
                drop(full)
                return api_out(204, None, include, jqexpr)
            if len(p) == 4 and p[3] == "forks" and method == "POST":
                name = data.get("name") or p[2]
                fk = "%s/%s" % (user(), name)
                k, fm = find(fk)
                if not fm:
                    fm = make_repo(fk, private=m["private"], description=m.get("description"), parent=full, license=m.get("license"))
                    k = fk
                return api_out(202, rest(k, fm), include, jqexpr)
    if os.environ.get("FAKEGH_STATE"):   # the invite/access model of tests/fakegh.py
        sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
        import fakegh
        rest_argv = []
        skip = False
        for a in argv:
            if skip:
                skip = False
                continue
            if a in ("--jq", "-q"):
                skip = True
                continue
            rest_argv.append(a)
        fakegh.main(["api"] + rest_argv)   # exits
    return api_out(404, {"message": "Not Found", "documentation_url": "https://docs.github.com/rest"}, include, jqexpr)


def drop(full):
    p = remote_path(full)
    if os.path.realpath(p).startswith(os.path.realpath(os.path.join(C.fake_dir(), "remotes"))) and os.path.isdir(p):
        shutil.rmtree(p, onerror=_rm_readonly)
    C.update(lambda st: st.setdefault("gh", {}).setdefault("repos", {}).pop(full, None))


def _rm_readonly(fn, path, _exc):
    """git writes its objects read-only; Windows refuses to delete a read-only file until it is made writable."""
    import stat
    os.chmod(path, stat.S_IWRITE)
    fn(path)


# ------------------------------------------------------------------ gh auth
def auth(argv):
    sub = argv[0] if argv else None
    C.log("gh", FULL, event="auth_" + str(sub))
    if sub == "status":
        if not logged_in():
            C.say("You are not logged into any GitHub hosts. To log in, run: gh auth login", err=True)
            return 1
        src = "GH_TOKEN" if os.environ.get("GH_TOKEN") else ("GITHUB_TOKEN" if os.environ.get("GITHUB_TOKEN") else "keyring")
        scopes = ", ".join("'%s'" % s for s in C.scen("gh_scopes", ["gist", "read:org", "repo", "workflow"]))
        C.say("github.com\n  \u2713 Logged in to github.com account %s (%s)\n  - Active account: true\n"
              "  - Git operations protocol: https\n  - Token: gho_************************************\n  - Token scopes: %s"
              % (user(), src, scopes))
        return 0
    if sub == "token":
        t = env_token() or (C.scen("gh_token", "gho_fakeTokenForTestsOnly0000000000000") if logged_in() else None)
        if not t:
            C.say("no oauth token found for github.com", err=True)
            return 1
        C.say(t)
        return 0
    if sub == "login":
        if "--with-token" in argv:
            if not sys.stdin.read().strip():
                C.say("no token provided", err=True)
                return 1
        else:
            C.say("! First copy your one-time code: %04X-%04X" % (random.getrandbits(16), random.getrandbits(16)), err=True)
            C.say("Open this URL to continue in your web browser: https://github.com/login/device", err=True)
        C.update(lambda st: st.setdefault("gh", {}).__setitem__("logged_in", True))
        C.say("\u2713 Authentication complete.\n\u2713 Logged in as %s" % user(), err=True)
        return 0
    if sub == "logout":
        if not C.load().get("gh", {}).get("logged_in"):
            C.say("not logged in to any hosts", err=True)
            return 1
        C.update(lambda st: st.setdefault("gh", {}).__setitem__("logged_in", False))
        C.say("\u2713 Logged out of github.com account %s" % user(), err=True)
        return 0
    if sub == "setup-git":
        return 0
    C.say("fake gh: unknown auth command %s" % argv, err=True)
    return 2


# ------------------------------------------------------------------ gh repo
def resolve(ref):
    if not ref:
        p = git("remote", "get-url", "origin", check=False)
        if p.returncode != 0:
            return None
        ref = p.stdout.strip()
    m = re.search(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", ref)
    if m:
        return "%s/%s" % m.groups()
    if "/" not in ref:
        return "%s/%s" % (user(), ref)
    return ref


def not_found(full):
    C.say("GraphQL: Could not resolve to a Repository with the name '%s'. (repository)" % full, err=True)
    return 1


def gql(full, m, fields):
    o, r = full.split("/", 1)
    lic = m.get("license")
    allf = {"name": r, "nameWithOwner": full, "owner": {"id": "O_fake", "login": o}, "url": "https://github.com/" + full,
            "sshUrl": "git@github.com:%s.git" % full, "isPrivate": m["private"], "visibility": "PRIVATE" if m["private"] else "PUBLIC",
            "defaultBranchRef": {"name": m.get("default_branch", "main")}, "description": m.get("description") or "",
            "licenseInfo": {"key": lic.lower(), "name": lic, "nickname": ""} if isinstance(lic, str) else None,
            "isFork": bool(m.get("parent")), "parent": {"nameWithOwner": m["parent"]} if m.get("parent") else None,
            "id": "R_fake%d" % (m.get("id") or 0), "createdAt": "2026-12-31T00:00:00Z", "pushedAt": "2026-12-31T00:00:00Z"}
    return {f: allf[f] for f in fields}


def repo(argv):
    sub = argv[0] if argv else None
    rest_ = argv[1:]
    C.log("gh", FULL, event="repo_" + str(sub))
    if not logged_in():
        C.say(NEED_AUTH, err=True)
        return 4
    vflags = ("--json", "--jq", "-q", "--source", "-s", "--remote", "-r", "--description", "-d", "--template", "--homepage", "-h",
              "--license", "-l", "--gitignore", "-g", "--team", "-t", "--branch", "-b", "--limit", "-L", "--visibility")
    pos = C.positional(rest_[:rest_.index("--")] if "--" in rest_ else rest_, vflags)
    if sub == "view":
        full = resolve(pos[0] if pos else None)
        if not full:
            C.say("none of the git remotes configured for this repository point to a known GitHub host. To tell gh about a new "
                  "GitHub host, please use `gh auth login`", err=True)
            return 1
        k, m = find(full)
        if not m:
            return not_found(full)
        fields = C.opt(rest_, "--json")
        if fields is not None:
            fl = [f for f in fields.split(",") if f]
            bad = [f for f in fl if f not in JSON_FIELDS]
            if bad or not fl:
                C.say("Unknown JSON field: %s\nAvailable fields:\n  %s" % (json.dumps(bad[0]) if bad else '""', "\n  ".join(JSON_FIELDS)),
                      err=True)
                return 1
            d = gql(k, m, fl)
            e = C.opt(rest_, "--jq", "-q")
            try:
                C.say(jq(d, e) if e else json.dumps(d))
            except JqUnsupported:
                return jq_fail(e)
            return 0
        C.say("name:\t%s\ndescription:\t%s\n--\n" % (k, m.get("description") or ""))
        return 0
    if sub == "create":
        name = pos[0] if pos else None
        src = C.opt(rest_, "--source", "-s")
        if not name and src:
            name = os.path.basename(os.path.abspath(src))
        if not name:
            C.say("at least one argument required in non-interactive mode", err=True)
            return 1
        vis = [v for v in ("--public", "--private", "--internal") if v in rest_] or ([C.opt(rest_, "--visibility")] if C.opt(rest_, "--visibility") else [])
        if not vis:
            C.say("--public, --private, or --internal required when not running interactively", err=True)
            return 1
        full = name if "/" in name else "%s/%s" % (user(), name)
        owner = full.split("/")[0]
        if owner != user() and owner not in orgs():
            C.say("GraphQL: %s cannot create a repository for %s. (createRepository)" % (user(), owner), err=True)
            return 1
        if find(full)[0]:
            C.say("GraphQL: Name already exists on this account (createRepository)", err=True)
            return 1
        srcdir = None
        if src:
            srcdir = os.path.abspath(src)
            if git("-C", srcdir, "rev-parse", "--git-dir", check=False).returncode != 0:
                C.say("current directory is not a git repository. Run `git init` to initialize it", err=True)
                return 1
            remote = C.opt(rest_, "--remote", "-r") or "origin"
            if remote in git("-C", srcdir, "remote").stdout.split():
                C.say('Unable to add remote "%s"' % remote, err=True)
                return 1
        m = make_repo(full, private=vis[0].lstrip("-").lower() != "public", description=C.opt(rest_, "--description", "-d"),
                      license=C.opt(rest_, "--license", "-l"))
        url = "https://github.com/" + full
        C.log("gh", FULL, event="repo_created", repo=full, private=m["private"])
        C.say(url)
        if srcdir:
            git("-C", srcdir, "remote", "add", remote, url + ".git")
            C.say("\u2713 Added remote %s.git" % url, err=True)
            if "--push" in rest_:
                git("-C", srcdir, "push", "--set-upstream", remote, "HEAD")
                C.say("\u2713 Pushed commits to %s.git" % url, err=True)
        elif "--clone" in rest_ or "-c" in rest_:
            git("clone", "-q", url + ".git", full.split("/")[1])
        return 0
    if sub == "clone":
        full = resolve(pos[0] if pos else None)
        if not full or not find(full)[0]:
            return not_found(full or "")
        dest = pos[1] if len(pos) > 1 else full.split("/")[1]
        extra = rest_[rest_.index("--") + 1:] if "--" in rest_ else []
        p = git("clone", "https://github.com/%s.git" % find(full)[0], dest, *extra, check=False)
        sys.stderr.write(p.stderr)
        return 0 if p.returncode == 0 else 1
    if sub == "delete":
        full = resolve(pos[0] if pos else None)
        k, m = find(full or "")
        if not m:
            return not_found(full or "")
        if "--yes" not in rest_ and "-y" not in rest_:
            C.say("--yes required when not running interactively", err=True)
            return 1
        drop(k)
        C.say("\u2713 Deleted repository %s" % k, err=True)
        return 0
    if sub == "list":
        owner = pos[0] if pos else user()
        rs = [(k, m) for k, m in repos().items() if k.split("/")[0].lower() == owner.lower()]
        fields = C.opt(rest_, "--json")
        if fields:
            d = [gql(k, m, [f for f in fields.split(",") if f in JSON_FIELDS]) for k, m in rs]
            e = C.opt(rest_, "--jq", "-q")
            try:
                C.say(jq(d, e) if e else json.dumps(d))
            except JqUnsupported:
                return jq_fail(e)
        else:
            for k, m in rs:
                C.say("%s\t%s\t%s" % (k, m.get("description") or "", "private" if m["private"] else "public"))
        return 0
    C.say("fake gh: unknown repo command %s" % argv, err=True)
    return 2


def main(argv):
    FULL[:] = argv
    C.utf8_stdio()
    cmd = argv[0] if argv else "--help"
    if cmd in ("--version", "version"):
        C.log("gh", argv, event="version")
        C.say("gh version %s (2026-11-20)\nhttps://github.com/cli/cli/releases/tag/v%s" % (VERSION, VERSION))
        return 0
    if cmd == "auth":
        return auth(argv[1:])
    if cmd == "api":
        return api(argv[1:])
    if cmd == "repo":
        return repo(argv[1:])
    C.log("gh", argv, event="unknown")
    C.say("fake gh: unknown command %s" % argv, err=True)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
