"""End-to-end: `lpc push`, `lpc deploy` and `lpc connect` run as real commands against fakes, no real GitHub or Cloudflare.

Everything is self-contained (no other test module needed):
  - fake `gh` and `wrangler` scripts first on PATH; every call is logged as a JSON line (args, never a token)
  - one local HTTP server plays the GitHub API (LPC_GH_API), the Cloudflare API (LPC_CF_API) and the deployed site
    (LPC_TEST_RESOLVE sends lpc's live check there)
  - a folder of local bare git repos is "github.com" for git (LPC_GH_GIT=file://...); the fake API makes the bare repo when
    a repo is created
  - HOME / LP_HOME in a temp folder, the vault on the file backend (never the login keychain), the LogicPacks API on a closed port

Run against the M6 code read-only:
  LPC_E2E_PYTHONPATH=<checkout of the connect branch>:<checkout of the core branch> \
    python3.12 -m unittest tests.lpc_e2e.test_e2e_ship -v
Without lp/lpc/ship.py + conn.py (the placeholders on lpc/main before M6 merges) every case skips with the reason.
"""
import http.server
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tests.lpc_e2e.run import lpc_cmd, lpc_env, python, skip_unless_lpc

GH_USER = {"login": "lpqa-e2e", "id": 424242, "name": "LP QA"}
CF_ACCOUNT = {"id": "0123456789abcdef0123456789abcdef", "name": "QA account"}

# PATH-first fakes. They log to $FAKE_LOG (one JSON object per line) and read their state from files, so a test can sign
# them in or out. Tokens are compared, never logged.
FAKE_GH = r'''#!%(py)s
import json, os, subprocess, sys
a = sys.argv[1:]
st = os.environ["FAKE_STATE"]
def log(**k):
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(dict(tool="gh", args=a, **k)) + "\n")
tokf = os.path.join(st, "gh-token")
if a[:2] == ["auth", "token"]:
    if os.path.isfile(tokf):
        log(ok=True)
        sys.stdout.write(open(tokf).read().strip() + "\n")
        sys.exit(0)
    log(ok=False)
    sys.stderr.write("no oauth token found for github.com\n")
    sys.exit(1)
if a[:2] == ["auth", "status"]:
    log(ok=os.path.isfile(tokf))
    sys.exit(0 if os.path.isfile(tokf) else 1)
if a[:2] == ["repo", "create"] and os.path.isfile(tokf):
    full = a[2] if "/" in a[2] else "%(login)s/" + a[2]
    path = os.path.join(st, "remotes", full + ".git")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", path], check=True)
    log(ok=True, created=full)
    print("https://github.com/" + full)
    sys.exit(0)
log(ok=False, unknown=True)
sys.stderr.write("fake gh: not handled\n")
sys.exit(1)
'''

FAKE_WRANGLER = r'''#!%(py)s
import json, os, sys
a = sys.argv[1:]
st = os.environ["FAKE_STATE"]
def log(**k):
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(dict(tool="wrangler", args=a, **k)) + "\n")
tokf = os.path.join(st, "wrangler-token")
inn = os.path.isfile(tokf)
tok = open(tokf).read().strip() if inn else None
if a[:2] == ["login", "--help"]:
    log()
    print("wrangler login\n  --browser  open a browser\n  --device   sign in with a device code")
    sys.exit(0)
if a[:1] == ["whoami"]:
    log(logged_in=inn)
    print(json.dumps({"loggedIn": True, "authType": "OAuth Token", "email": "qa@example.invalid",
                      "accounts": [%(acc)s]} if inn else {"loggedIn": False}))
    sys.exit(0)
if a[:2] == ["auth", "token"]:
    log(logged_in=inn)
    if not inn:
        sys.stderr.write("Not logged in.\n")
        sys.exit(1)
    print(json.dumps({"type": "oauth", "token": tok}))
    sys.exit(0)
if a[:2] == ["pages", "deploy"]:
    d = a[2]
    files = sorted(os.path.relpath(os.path.join(b, f), d).replace(os.sep, "/") for b, _, fs in os.walk(d) for f in fs)
    proj = a[a.index("--project-name") + 1]
    log(dir=d, files=files, project=proj, token_ok=bool(inn and os.environ.get("CLOUDFLARE_API_TOKEN") == tok),
        account=os.environ.get("CLOUDFLARE_ACCOUNT_ID"))
    if not inn:
        sys.stderr.write("Not logged in.\n")
        sys.exit(1)
    print("Uploaded %%d files\nDeployment complete! Take a peek over at https://1a2b3c4d.%%s.pages.dev" %% (len(files), proj))
    sys.exit(0)
log(unknown=True)
sys.stderr.write("fake wrangler: not handled\n")
sys.exit(1)
'''


class Fake(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, state):
        super().__init__(("127.0.0.1", 0), Handler)
        self.state = state
        self.calls = []            # (method, path, body, auth_ok)
        self.gh_token = None       # what the GitHub API accepts
        self.cf_token = None       # what the Cloudflare API accepts
        self.repos = {}            # full name -> repo json
        self.projects = {}         # Pages project name -> json
        self.lock = threading.Lock()

    def count(self, method, prefix):
        return sum(1 for c in self.calls if c[0] == method and c[1].split("?")[0].startswith(prefix))


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        if self.path.startswith("/gh/"):
            self.send_header("X-OAuth-Scopes", "repo, workflow")
        self.end_headers()
        self.wfile.write(b)

    def _do(self, method):
        s = self.server
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        auth = self.headers.get("Authorization") or ""
        path = self.path
        if path.startswith("/gh/"):
            ok = bool(s.gh_token) and auth == "Bearer " + s.gh_token
        elif path.startswith("/cf/"):
            ok = bool(s.cf_token) and auth == "Bearer " + s.cf_token
        else:
            ok = True
        with s.lock:
            s.calls.append((method, path, body, ok))
        if not ok:
            if path.startswith("/cf/"):
                return self._send(401, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]})
            return self._send(401, {"message": "Bad credentials"})
        p = path.split("?")[0]
        if p.startswith("/gh/"):
            return self._gh(method, p[3:], body)
        if p.startswith("/cf/"):
            return self._cf(method, p[3:], body)
        # the deployed site (lpc's live check, sent here by LPC_TEST_RESOLVE with the Host header kept)
        host = (self.headers.get("Host") or "").split(":")[0]
        live = any(host == pr["subdomain"] or host.endswith("." + pr["subdomain"]) for pr in s.projects.values())
        return self._send(200 if live else 404, {"host": host})

    def _gh(self, method, p, body):
        s = self.server
        if method == "GET" and p == "/user":
            return self._send(200, GH_USER)
        if method == "GET" and p.startswith("/repos/"):
            full = p[len("/repos/"):]
            if full in s.repos:
                return self._send(200, s.repos[full])
            return self._send(404, {"message": "Not Found"})
        if method == "POST" and p in ("/user/repos",) or (method == "POST" and p.startswith("/orgs/") and p.endswith("/repos")):
            owner = GH_USER["login"] if p == "/user/repos" else p.split("/")[2]
            full = "%s/%s" % (owner, body["name"])
            if full in s.repos:
                return self._send(422, {"message": "Repository creation failed.", "errors": [{"message": "name already exists"}]})
            bare = os.path.join(s.state, "remotes", full + ".git")
            os.makedirs(os.path.dirname(bare), exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", bare], check=True)
            s.repos[full] = {"full_name": full, "private": bool(body.get("private")), "html_url": "https://github.com/" + full}
            return self._send(201, s.repos[full])
        return self._send(404, {"message": "Not Found (fake GitHub: %s %s)" % (method, p)})

    def _cf(self, method, p, body):
        s = self.server
        ok = lambda r: self._send(200, {"success": True, "errors": [], "result": r})
        if method == "GET" and p == "/accounts":
            return ok([CF_ACCOUNT])
        if method == "GET" and p == "/user/tokens/verify":
            return ok({"status": "active"})
        pre = "/accounts/%s/pages/projects" % CF_ACCOUNT["id"]
        if method == "GET" and p.startswith(pre + "/"):
            name = p[len(pre) + 1:]
            if name in s.projects:
                return ok(s.projects[name])
            return self._send(404, {"success": False, "errors": [{"code": 8000007, "message": "Project not found."}]})
        if method == "POST" and p == pre:
            name = body["name"]
            s.projects[name] = {"name": name, "subdomain": "%s.pages.dev" % name, "production_branch": body.get("production_branch")}
            return ok(s.projects[name])
        return self._send(404, {"success": False, "errors": [{"code": 7003, "message": "fake Cloudflare: no route %s %s" % (method, p)}]})

    def do_GET(self):
        self._do("GET")

    def do_POST(self):
        self._do("POST")

    def do_PUT(self):
        self._do("PUT")


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except OSError:
        return None


def git(*args, cwd=None):
    r = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout.strip()


class ShipCase(unittest.TestCase):
    """One temp world per test: home, fakes on PATH, fake API server, remotes."""

    def setUp(self):
        if sys.platform.startswith("win"):
            self.skipTest("the fake gh/wrangler are #! scripts (POSIX only)")
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        self.tmp = tempfile.mkdtemp(prefix="lpc-e2e-ship-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "fake-state")
        self.bin = os.path.join(self.tmp, "fakebin")
        self.log = os.path.join(self.tmp, "fake-log.jsonl")
        for d in (self.home, self.state, self.bin, os.path.join(self.state, "remotes")):
            os.makedirs(d, exist_ok=True)
        open(self.log, "w").close()
        py = python()
        for name, src in (("gh", FAKE_GH % {"py": py, "login": GH_USER["login"]}),
                          ("wrangler", FAKE_WRANGLER % {"py": py, "acc": json.dumps(CF_ACCOUNT)})):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(src)
            os.chmod(p, 0o755)
        self.srv = Fake(self.state)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env = lpc_env(self.home, LPC_GH_API=base + "/gh", LPC_CF_API=base + "/cf",
                           LPC_GH_GIT="file://" + os.path.join(self.state, "remotes"),
                           LPC_TEST_RESOLVE="127.0.0.1:%d" % self.srv.server_address[1],
                           FAKE_STATE=self.state, FAKE_LOG=self.log)
        for k in list(self.env):   # nothing of the caller's own GitHub / Cloudflare / git setup
            if k.startswith(("CLOUDFLARE_", "GH_", "GITHUB_", "GIT_", "WRANGLER_", "CF_")):
                del self.env[k]
        self.env["PATH"] = self.bin + os.pathsep + self.env.get("PATH", "/usr/bin:/bin")
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.secrets = []

    # ---------------------------------------------------------------- helpers
    def lpc(self, *argv, cwd=None, stdin=None, timeout=120):
        r = subprocess.run(lpc_cmd() + list(argv), env=self.env, cwd=cwd or self.tmp, capture_output=True, text=True, timeout=timeout,
                           input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL)
        for t in self.secrets:      # never print a token, also not in a failure message
            self.assertFalse(t in r.stdout or t in r.stderr, "a token was printed by `lpc %s`" % " ".join(argv))
        return r

    def js(self, r):
        lines = [l for l in r.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, "--json must print exactly one JSON line on stdout; got:\n%s\nstderr:\n%s" % (r.stdout, r.stderr[-2000:]))
        return json.loads(lines[0])

    def fake_calls(self, tool=None):
        with open(self.log) as f:
            rows = [json.loads(l) for l in f if l.strip()]
        return [x for x in rows if tool is None or x["tool"] == tool]

    def token(self, prefix):
        t = prefix + secrets.token_hex(20)
        self.secrets.append(t)
        return t

    def gh_sign_in(self):
        t = self.token("gho_")
        with open(os.path.join(self.state, "gh-token"), "w") as f:
            f.write(t)
        self.srv.gh_token = t
        return t

    def wrangler_sign_in(self):
        """What `wrangler login` leaves: its config file (an expired access token, so lpc asks wrangler for a fresh one)."""
        t = self.token("cfoauth_")
        with open(os.path.join(self.state, "wrangler-token"), "w") as f:
            f.write(t)
        cfg = os.path.join(self.env["XDG_CONFIG_HOME"], ".wrangler", "config")
        os.makedirs(cfg, exist_ok=True)
        with open(os.path.join(cfg, "default.toml"), "w") as f:
            f.write('oauth_token = "expired-not-used"\nexpiration_time = "2000-01-01T00:00:00.000Z"\n'
                    'refresh_token = "fake-refresh"\nscopes = ["account:read"]\n')
        self.srv.cf_token = t
        return t

    def wait_bg(self):
        """lp's Cloudflare status may refresh the account in a background process: let ours end before the temp home goes."""
        f = os.path.join(self.env["LP_HOME"], "cloudflare-refresh.pid")
        try:
            with open(f) as fh:
                pid = json.load(fh).get("pid")
        except (OSError, ValueError):
            return
        end = time.time() + 30
        while pid and time.time() < end:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.2)

    def site(self, name="qa-site"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d)
        with open(os.path.join(d, "index.html"), "w") as f:
            f.write("<!doctype html><title>qa</title><h1>hello from lpc e2e</h1>\n")
        with open(os.path.join(d, ".env"), "w") as f:
            f.write("LOCAL_ONLY=1\n")
        return d


@skip_unless_lpc("ship", "push")
class TestPush(ShipCase):
    def project(self, name="qa-proj"):
        d = os.path.join(self.tmp, name)
        os.makedirs(d)
        with open(os.path.join(d, "README.md"), "w") as f:
            f.write("# qa\n")
        with open(os.path.join(d, "app.py"), "w") as f:
            f.write("print('hi')\n")
        with open(os.path.join(d, ".env"), "w") as f:
            f.write("LOCAL_ONLY=1\n")
        return d

    def test_push_creates_repo_once_and_pushes(self):
        self.gh_sign_in()
        d = self.project()
        r = self.lpc("push", "--yes", "--json", cwd=d)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        j = self.js(r)
        full = "%s/qa-proj" % GH_USER["login"]
        self.assertTrue(j.get("ok"), j)
        self.assertEqual(j["repo"], full)
        self.assertIs(j["created"], True)
        self.assertIs(j["private"], True, "--yes with no visibility must make a private repo")
        self.assertEqual(j["branch"], "main")
        self.assertEqual(j["url"], "https://github.com/" + full)
        creates = self.srv.count("POST", "/gh/user/repos") + sum(1 for c in self.fake_calls("gh") if c["args"][:2] == ["repo", "create"])
        self.assertEqual(creates, 1)
        self.assertTrue(all(c[3] for c in self.srv.calls if c[1].startswith("/gh/")), "every GitHub call carried the gh login's token")
        bare = os.path.join(self.state, "remotes", full + ".git")
        self.assertEqual(git("--git-dir", bare, "rev-parse", "refs/heads/main"), j["commit"], "the push reached the remote")
        files = git("--git-dir", bare, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertIn("app.py", files)
        self.assertIn(".gitignore", files)
        self.assertNotIn(".env", files, ".env must never be pushed")
        self.assertTrue(any(c["args"][:2] == ["auth", "token"] and c.get("ok") for c in self.fake_calls("gh")),
                        "the token came from `gh auth token`")

        # second push: same repo, no second create, the new commit lands
        with open(os.path.join(d, "app.py"), "a") as f:
            f.write("print('again')\n")
        r2 = self.lpc("push", "--yes", "--json", cwd=d)
        self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
        j2 = self.js(r2)
        self.assertIs(j2["created"], False)
        self.assertEqual(j2["repo"], full)
        self.assertNotEqual(j2["commit"], j["commit"])
        creates2 = self.srv.count("POST", "/gh/user/repos") + sum(1 for c in self.fake_calls("gh") if c["args"][:2] == ["repo", "create"])
        self.assertEqual(creates2, 1, "the second push must not create the repo again")
        self.assertEqual(git("--git-dir", bare, "rev-parse", "refs/heads/main"), j2["commit"])

    def test_push_without_gh_login(self):
        d = self.project("qa-nologin")
        r = self.lpc("push", "--yes", "--json", cwd=d)
        self.assertEqual(r.returncode, 9, "not connected = missing_dependency (9) in lpc's exit table; stderr: %s" % r.stderr[-2000:])
        j = self.js(r)
        self.assertIs(j["ok"], False)
        self.assertEqual(j["exit_code"], 9)
        self.assertEqual(j["error"]["code"], "missing_dependency")
        msg = j["error"]["message"] + " " + (j["error"].get("hint") or "")
        self.assertIn("lpc connect github", msg)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.srv.count("POST", "/gh/"), 0, "nothing was created on GitHub")
        self.assertEqual(os.listdir(os.path.join(self.state, "remotes")), [])

    def test_push_without_gh_login_plain_text(self):
        d = self.project("qa-nologin-text")
        r = self.lpc("push", "--yes", cwd=d)
        self.assertEqual(r.returncode, 9)
        self.assertIn("lpc connect github", r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)


@skip_unless_lpc("ship", "deploy")
class TestDeploy(ShipCase):
    def test_deploy_with_wrangler_login(self):
        self.wrangler_sign_in()
        self.addCleanup(self.wait_bg)
        c = self.lpc("connect", "cloudflare", "--json")
        self.assertEqual(c.returncode, 0, c.stderr[-3000:])
        cj = self.js(c)
        self.assertEqual(cj.get("connected"), "cloudflare")
        self.assertEqual(cj.get("how"), "wrangler")
        self.assertEqual((cj.get("account") or {}).get("id"), CF_ACCOUNT["id"])

        d = self.site()
        r = self.lpc("deploy", "--yes", "--json", "--wait", "10", cwd=d)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        j = self.js(r)
        self.assertTrue(j.get("ok"), j)
        self.assertEqual(j["kind"], "pages")
        self.assertEqual(j["project"], "qa-site")
        self.assertEqual(j["url"], "https://qa-site.pages.dev")
        self.assertIs(j.get("verified"), True, "the live check answered 200 (fake site)")
        deploys = [x for x in self.fake_calls("wrangler") if x["args"][:2] == ["pages", "deploy"]]
        self.assertEqual(len(deploys), 1)
        dep = deploys[0]
        self.assertEqual(dep["project"], "qa-site")
        self.assertTrue(dep["token_ok"], "wrangler got the signed-in token in CLOUDFLARE_API_TOKEN")
        self.assertEqual(dep["account"], CF_ACCOUNT["id"])
        self.assertIn("index.html", dep["files"], "the site folder was uploaded")
        self.assertNotIn(".env", dep["files"], ".env must never be uploaded")
        self.assertEqual(self.srv.count("POST", "/cf/accounts/%s/pages/projects" % CF_ACCOUNT["id"]), 1, "the Pages project was made once")

    def test_deploy_not_connected(self):
        d = self.site("qa-site-out")
        r = self.lpc("deploy", "--yes", "--json", "--no-verify", cwd=d)
        self.assertEqual(r.returncode, 9, r.stderr[-2000:])
        j = self.js(r)
        self.assertIs(j["ok"], False)
        self.assertEqual(j["error"]["code"], "missing_dependency")
        self.assertIn("lpc connect cloudflare", j["error"]["message"] + " " + (j["error"].get("hint") or ""))
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([x for x in self.fake_calls("wrangler") if x["args"][:2] == ["pages", "deploy"]], [], "nothing was uploaded")

    # Was a known gap in M6 (lp cloudflare login wording, exit 1): fixed by wording-drift (out.lpc_words, cf_token exit 9).
    def test_deploy_wrangler_signed_out_after_connect(self):
        """Connected once with wrangler, then wrangler's sign-in went away: plain message, lpc's own command named."""
        self.wrangler_sign_in()
        self.addCleanup(self.wait_bg)
        c = self.lpc("connect", "cloudflare", "--json")
        self.assertEqual(c.returncode, 0, c.stderr[-3000:])
        os.remove(os.path.join(self.state, "wrangler-token"))
        os.remove(os.path.join(self.env["XDG_CONFIG_HOME"], ".wrangler", "config", "default.toml"))
        d = self.site("qa-site-gone")
        r = self.lpc("deploy", "--yes", "--json", "--no-verify", cwd=d)
        self.assertNotEqual(r.returncode, 0)
        j = self.js(r)
        self.assertIs(j["ok"], False)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual([x for x in self.fake_calls("wrangler") if x["args"][:2] == ["pages", "deploy"]], [])
        self.assertEqual(r.returncode, 9, "not signed in = missing_dependency, like the never-connected case")
        text = j["error"]["message"] + " " + (j["error"].get("hint") or "")
        self.assertIn("lpc connect cloudflare", text, "say which lpc command fixes it")


@skip_unless_lpc("conn", "connect_github")
class TestConnect(ShipCase):
    def test_connect_github_token_stdin_stored_never_printed(self):
        tok = self.token("ghp_")
        self.srv.gh_token = tok
        r = self.lpc("connect", "github", "--token-stdin", "--json", stdin=tok + "\n")
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        j = self.js(r)
        self.assertTrue(j.get("ok"), j)
        self.assertEqual(j["connected"], "github")
        self.assertEqual(j["login"], GH_USER["login"])
        self.assertEqual(j["how"], "token")
        self.assertTrue(j.get("hint") and tok not in j["hint"], "a masked hint only")

        lp_home = self.env["LP_HOME"]
        for f in ("connections.json", "keys.json", "vault.bin"):
            p = os.path.join(lp_home, f)
            self.assertTrue(os.path.isfile(p), "%s is written" % f)
            with open(p, "rb") as fh:
                self.assertFalse(tok.encode() in fh.read(), "%s must not hold the token in the clear" % f)
        meta = load(os.path.join(lp_home, "keys.json"))
        self.assertIn("LPC_GITHUB", meta, "the vault entry the module documents (conn.VAULT['github'])")
        self.assertEqual(meta["LPC_GITHUB"].get("provider"), "github")
        self.assertIn("api.github.com", meta["LPC_GITHUB"].get("hosts") or [])
        rec = load(os.path.join(lp_home, "connections.json"))["github"]
        self.assertEqual(rec["login"], GH_USER["login"])

        # the vault really holds it (decrypted in a child; only a yes/no comes back)
        chk = subprocess.run([python(), "-c", "import sys; from lp import vault; "
                              "print(vault.Vault().get('LPC_GITHUB') == sys.stdin.read().strip())"],
                             env=self.env, input=tok, capture_output=True, text=True, timeout=60, cwd=self.tmp)
        self.assertEqual(chk.stdout.strip(), "True", chk.stderr[-1000:])

        ls = self.lpc("connect", "ls", "--json")
        self.assertEqual(ls.returncode, 0, ls.stderr[-2000:])
        gh = [x for x in self.js(ls)["connections"] if x["name"] == "github"][0]
        self.assertIs(gh["connected"], True)

        # and push uses it with no gh login on this computer
        d = os.path.join(self.tmp, "qa-vault-push")
        os.makedirs(d)
        with open(os.path.join(d, "main.py"), "w") as f:
            f.write("print(1)\n")
        p = self.lpc("push", "--yes", "--json", cwd=d)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        pj = self.js(p)
        self.assertIs(pj["created"], True)
        self.assertFalse(any(c["args"][:2] == ["auth", "token"] and c.get("ok") for c in self.fake_calls("gh")))

    def test_connect_github_bad_token_refused(self):
        self.srv.gh_token = self.token("ghp_")
        bad = self.token("ghp_")
        r = self.lpc("connect", "github", "--token-stdin", "--json", stdin=bad + "\n")
        self.assertEqual(r.returncode, 13, r.stderr[-2000:])
        j = self.js(r)
        self.assertEqual(j["error"]["code"], "forbidden")
        self.assertNotIn("github", load(os.path.join(self.env["LP_HOME"], "connections.json")) or {})

    def test_connect_github_needs_token_no_prompt(self):
        """Non-interactive, no gh login, no token given: fails plainly (no hang, no prompt)."""
        r = self.lpc("connect", "github", "--no-gh", "--json")
        self.assertNotEqual(r.returncode, 0)
        j = self.js(r)
        self.assertIs(j["ok"], False)
        self.assertIn("--token-stdin", j["error"]["message"] + " " + (j["error"].get("hint") or ""))


if __name__ == "__main__":
    unittest.main()
