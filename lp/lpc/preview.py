"""lpc deploy --preview: a per-branch preview on the user's OWN Cloudflare that never touches production.

  Pages   -> `wrangler pages deploy DIR --project-name P --branch B`: Cloudflare keeps the branch alias
             https://<alias>.<project>.pages.dev pointing at the newest deploy of that branch.
  Workers -> `wrangler versions upload --name W --preview-alias A`: a new Worker version that is NOT deployed (production keeps
             serving the old one) plus its preview URLs https://<alias>-<worker>.<sub>.workers.dev (and <version>-<worker>...).

The branch: --branch, else the CI branch variables lp's deploy already honours, else git (`symbolic-ref`), and on a detached
HEAD the short commit sha. A production branch (main/master/production in any case, or the Pages project's production branch)
is refused: a preview must never replace the live site. A branch name with characters other than A-Z a-z 0-9 . _ / - is refused
too: the name reaches wrangler's argv, and on Windows wrangler.cmd runs through cmd.exe, where & | % < > ^ would run commands
(a PR branch name comes from the PR author in CI). Then the preview URL is fetched until it answers HTTP 200.

deploy(root, ...) returns {"kind": "pages"|"worker", "url", "branch", "alias", "preview": True, "production": False, ...};
the full --json shape is in docs/lpc/deploy.md. Tokens reach wrangler only through its environment, never argv or output.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

from lp.util import LpError

from . import conn, ship

USAGE, FORBIDDEN, NETWORK, MISSING, NOT_FOUND = 2, 13, 12, 9, 6
PROD = ("main", "master", "production")
# CI branch variables, most specific first: a PR/MR source branch before the ref being built. GitLab, CircleCI, Buildkite and
# Bitbucket check out a detached HEAD, so without these their previews would be named after the commit.
CI_VARS = ("LPD_BRANCH", "GITHUB_HEAD_REF", "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "GITHUB_REF_NAME", "CI_COMMIT_REF_NAME",
           "CIRCLE_BRANCH", "BUILDKITE_BRANCH", "BITBUCKET_BRANCH", "CF_PAGES_BRANCH")
SAFE_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
COMPAT_DATE = "2025-01-01"


def _say(*a):
    sys.stderr.write(" ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


# ------------------------------------------------------------------ which branch
def _git(root, *args):
    try:
        r = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def check_branch(branch, where="the branch"):
    """Only A-Z a-z 0-9 . _ / - (and not starting with -): anything else could reach cmd.exe through wrangler.cmd on Windows."""
    if not SAFE_BRANCH.fullmatch(branch) or branch.startswith("-"):
        raise LpError("%s name %r has characters lpc does not pass to wrangler (only A-Z a-z 0-9 . _ / - are allowed; on Windows "
                      "others such as & | %% can run commands). Name the preview: lpc deploy --preview --branch my-feature"
                      % (where, branch[:120]), code=USAGE)
    return branch


def branch_of(root, given=None):
    """(branch, source): source is flag | env | git | detached. Raises (usage) when there is nothing to name the preview by,
    or when the name has characters that are not safe in wrangler's argv (see check_branch)."""
    if given and given.strip():
        return check_branch(given.strip(), "--branch"), "flag"
    for e in CI_VARS:
        if (os.environ.get(e) or "").strip():
            return check_branch(os.environ[e].strip(), "the branch in $%s" % e), "env"
    b = _git(root, "symbolic-ref", "--short", "-q", "HEAD")
    if b:
        return check_branch(b), "git"
    sha = _git(root, "rev-parse", "--short", "HEAD")
    if sha:
        return check_branch(sha), "detached"
    raise LpError("no branch to name the preview by: %s is not a git repo with a commit. Give one: lpc deploy --preview --branch NAME"
                  % root, code=USAGE)


def pages_alias(branch):
    """The Pages branch alias Cloudflare makes: lower case, anything but a-z 0-9 - becomes -, at most 28 characters."""
    return re.sub(r"[^a-z0-9-]", "-", branch.lower())[:28].strip("-")


def worker_alias(branch, worker, detached=False):
    """A Workers preview alias: a-z 0-9 -, starts with a letter, and <alias>-<worker> fits one 63-character DNS label.
    None when the Worker name leaves no room (then only the version preview URL exists)."""
    a = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", branch.lower())).strip("-")
    if detached:
        a = "sha-" + a
    elif not a or not a[0].isalpha():
        a = "b-" + a
    room = 63 - len(worker) - 1
    if room < 1:
        return None
    return a[:room].strip("-") or None


def _refuse_prod(branch, prod_branch=None):
    # case-insensitive: Cloudflare compares exactly, but `Main` as a "preview" is almost surely a mistake
    if branch.lower() in PROD or (prod_branch and branch.lower() == prod_branch.lower()):
        raise LpError("%s is the production branch: a preview never replaces the live site. Switch to a feature branch, or name the "
                      "preview: lpc deploy --preview --branch my-feature (a plain `lpc deploy` updates production)" % branch, code=USAGE)


# ------------------------------------------------------------------ wrangler
NEW_WORKER = re.compile(r"code:\s*10007\b|does not exist on your account|script_not_found|Worker .{0,80}not found|"
                        r"could not find (a|the) Worker|no such (Worker|script)", re.I)


def _classify(txt):
    if re.search(r"code:\s*10000\b|Authentication error", txt):
        return FORBIDDEN
    if re.search(r"ENOTFOUND|ECONNREFUSED|ETIMEDOUT|ECONNRESET|fetch failed", txt):
        return NETWORK
    return 1


def wrangler(args, acc, cwd=None, what="wrangler", new_worker=None):
    """Runs wrangler with the token in its environment. Returns its output (tokens scrubbed); raises with a classified code.
    new_worker: the Worker's name for `versions upload`: wrangler refuses a version of a Worker that was never deployed."""
    from lp import cflogin, deploy as D
    try:
        cmd = cflogin.wrangler()
    except LpError as e:
        raise LpError("%s\nA preview deploy needs wrangler (Node.js 20+)." % e, code=MISSING)
    r = D._run_step(cmd + args, what, cwd=cwd, env=ship._wrangler_env(acc))
    txt = conn.scrub((r.stdout or "") + (r.stderr or ""))
    if r.returncode != 0:
        if new_worker and NEW_WORKER.search(txt):
            e = LpError("the Worker %s does not exist on your Cloudflare yet, and a preview is a new version of an existing Worker. "
                        "Deploy it once to production with a plain `lpc deploy`, then previews work.\nwrangler said:\n%s"
                        % (new_worker, txt[-1500:]), code=NOT_FOUND)
            e.hint = "lpc deploy (once, to create the Worker), then lpc deploy --preview"
            raise e
        raise LpError("wrangler %s failed:\n%s" % (" ".join(args[:2]), txt[-3000:]), code=_classify(txt))
    return txt


# ------------------------------------------------------------------ Pages
def preview_pages(root, info, name, branch, out):
    from lp import deploy as D
    acc = conn.cf_account()
    proj = ship.pages_project(acc, name)
    _refuse_prod(branch, proj.get("production_branch"))
    alias = pages_alias(branch)
    if not alias:
        raise LpError("the branch name %r leaves no Pages alias (only symbols): give --branch NAME" % branch, code=USAGE)
    built = D.build_frontend(info["fe"], None)
    tmp = tempfile.mkdtemp(prefix="lpc-preview-")
    try:
        n, skipped = ship.stage_site(built, tmp)
        if skipped:
            out("  not uploaded (secret files stay local, a site is public): %s" % ", ".join(skipped))
        out("  uploading %d files to your Cloudflare Pages project %s as a preview of branch %s ..." % (n, name, branch))
        txt = wrangler(["pages", "deploy", tmp, "--project-name", name, "--branch", branch, "--commit-dirty=true"], acc, what="uploading")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    sub = proj.get("subdomain") or "%s.pages.dev" % name
    m = re.search(r"alias URL:\s*(https://[a-z0-9.-]+\.pages\.dev)", txt, re.I)
    url = m.group(1) if m else "https://%s.%s" % (alias, sub)
    dep = [u for u in re.findall(r"https://[a-z0-9.-]+\.pages\.dev", txt) if u != url]
    return {"kind": "pages", "project": name, "alias": alias, "url": url, "deployment_url": dep[-1] if dep else None, "files": n}


# ------------------------------------------------------------------ Workers
def preview_worker(root, info, name, branch, detached, out):
    acc = conn.cf_account()
    if info["kind"] == "worker":
        name = info.get("name") or name
    alias = worker_alias(branch, name, detached)
    args = ["versions", "upload"]
    if info["kind"] == "worker-api":
        args += [os.path.relpath(info["file"], root).replace(os.sep, "/"), "--compatibility-date", COMPAT_DATE]
    elif os.path.basename(info["config"]) != "wrangler.toml":
        args += ["--config", os.path.basename(info["config"])]
    args += ["--name", name, "--message", "lpc deploy --preview (branch %s)" % branch[:80]]
    if alias:
        args += ["--preview-alias", alias]
    out("  wrangler versions upload %s (preview of branch %s; production keeps serving the current version) ..." % (name, branch))
    txt = wrangler(args, acc, cwd=root, what="uploading a version", new_worker=name)
    vid = (re.search(r"Version ID:\s*([0-9a-f][0-9a-f-]{7,})", txt) or [None, None])[1]
    aurl = (re.search(r"Preview Alias URL:\s*(https://\S+)", txt) or [None, None])[1]
    vurl = (re.search(r"Version Preview URL:\s*(https://\S+)", txt) or [None, None])[1]
    res = {"kind": "worker", "worker": name, "alias": alias, "version_id": vid, "version_url": vurl, "url_guessed": False}
    url = aurl or vurl
    if not url:
        label = alias or (vid or "")[:8]
        if not label:
            raise LpError("wrangler uploaded a version of %s but printed no preview URL and no version ID, so there is no preview "
                          "address to give. Production is untouched. Check the Worker's versions in the Cloudflare dashboard, or "
                          "update wrangler (3.78+ prints preview URLs)" % name)
        url = "https://%s-%s.%s.workers.dev" % (label, name, _workers_sub(acc))
        res["url_guessed"] = True
        res["note"] = ("wrangler printed no preview URL, so lpc built this URL itself and it may not exist: Preview URLs may be off "
                       "for this Worker (dashboard: the Worker > Settings > Domains & Routes > Preview URLs), or this wrangler is "
                       "older than 3.78")
        out("  note: " + res["note"])
    res["url"] = url
    return res


def _workers_sub(acc):
    """The account's workers.dev subdomain; an unreachable Cloudflare is a network error (12), not a generic one."""
    try:
        s = (conn.cf("GET", "/accounts/%s/workers/subdomain" % acc) or {}).get("subdomain")
    except conn.ApiError as e:
        if e.code == FORBIDDEN:
            raise
        s = None
    except LpError as e:
        if getattr(e, "code", None) != NETWORK:
            raise
        raise LpError("the preview version was uploaded, but Cloudflare did not answer when lpc asked for the workers.dev "
                      "subdomain: %s" % e, code=NETWORK)
    if not s:
        raise LpError("this Cloudflare account has no workers.dev subdomain yet: open Workers & Pages once in the dashboard to "
                      "pick one", code=NOT_FOUND)
    return s


# ------------------------------------------------------------------ both
def deploy(root, name=None, branch=None, check=True, wait=90, out=_say):
    """Per-branch preview of the folder. Returns {"kind", "url", "branch", "alias", "preview": True, "production": False, ...}."""
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise LpError("no such folder: %s" % root, code=NOT_FOUND)
    info = ship.detect(root)
    name = ship.app_name(root, name)
    b, source = branch_of(root, branch)
    _refuse_prod(b)
    if info["kind"] == "pages":
        res = preview_pages(root, info, name, b, out)
    else:
        res = preview_worker(root, info, name, b, source == "detached", out)
    res.update(branch=b, branch_source=source, preview=True, production=False)
    if check:
        # a URL lpc made up (wrangler printed none) gets one look, not the full wait: it most likely does not exist
        v = ship.verify(res["url"], 0 if res.get("url_guessed") else wait)
        res.update(verified=v["ok"], status=v["status"], verify_secs=v["secs"])
    return res


def text(res):
    lines = ["Preview: %s" % res["url"],
             "  branch   %s%s" % (res["branch"], " (detached HEAD: the commit)" if res.get("branch_source") == "detached" else ""),
             "  %s" % ("Pages project %s, branch alias %s (production untouched)" % (res["project"], res["alias"]) if res["kind"] == "pages"
                       else "Worker %s, version %s (not deployed: production untouched)" % (res["worker"], (res.get("version_id") or "?")[:8]))]
    if res.get("url_guessed"):
        lines.append("  note     wrangler printed no preview URL; lpc built this one and it may not exist")
    if "verified" in res:
        lines.append("  checked  %s" % ("HTTP 200 in %s s" % res["verify_secs"] if res["verified"] else
                                        "no HTTP 200 yet (last answer: %s); a new preview can take a minute" % (res["status"] or "none")))
    return "\n".join(lines)
