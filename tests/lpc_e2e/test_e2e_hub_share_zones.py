"""Cross e2e: the hub (with the GPU sessions, Spaces and Email tiles), `lpc share` and zones in ONE run, through the real commands.

    LPC_E2E_LPWS=/path/to/lpws python3 -m unittest discover -s tests -p 'test_e2e_hub_share_zones.py' -v
    LPC_E2E_LPWS=/path/to/lpws python3 tests/lpc_e2e/test_e2e_hub_share_zones.py
    (or LPC_E2E_BIN_DIR=<folder with lpws, and lpmail for the Email tile>)

The real lpws (with `lpws hub`, zones and the share port) is needed: without one every test is skipped and says why. The lpc
under test is the real router (tests/lpc_e2e/run.py: LPC_UNDER_TEST, else python -m lp.lpc.main) in a temp HOME, with the
LogicPacks API pointed at a closed port (and, for one share, at a server that says 503 to everything), a signed-in canary key
and a canary provider key (so the API-down path is the signed-in one), and tests/lpc_e2e/fake_cloudflared.py as cloudflared
(LPC_CLOUDFLARED: no network; it forwards visitors to the lpws share port with the secret Host and Cloudflare's headers).

One run, in order:
  1. `lpc DIR --no-open --json` starts the hub; a second call reuses it (--json shapes checked).
  2. The hub page: tiles (Spaces, Email, Terminal) in its script; /api/state says "own keys" and offers sign-in (lpc gave the hub
     its Python); a GPU rental handed over the way `lpc gpu --open` does (lp.gpurent.records.hub_publish) is listed without
     its commands; Spaces answers through the hub; Email opens (or, with no lpmail, says it plainly, never "open with lpc").
  3. The hub opens the folder's code workspace (lpws); `lpc share DIR --json` serves THAT lpws (one lpws per folder), prints
     a quick link with the plain note and why (API down), one-time viewer + developer links; no secret on cloudflared's argv.
  4. Through the tunnel: a stranger gets nothing; a viewer reads but cannot write or open a terminal; a developer waits,
     `lpc share --approve` lets them in, their terminal opens.
  5. Zones: the owner limits the developer (areas coding, one model) on the owner's port; through the tunnel /api/me and
     /api/zones/check say "You can use: ..." and refuse the rest, refusals are counted; the owner's page sees the same people.
  6. `lpc share --invite` / `--kick`; `lpc share --stop` ends cloudflared and the link, not the hub's lpws; a second stop says so.
  7. The API answering 503: quick link again, in human mode, with the plain note and why; Ctrl-C ends it.
  8. No secret anywhere: every lpc stdout/stderr, the hub/share logs, cloudflared's argv, and the process list during the share.
"""
import gzip
import hashlib
import http.client
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest

try:
    from .run import REPO, lpc_cmd, lpc_env, run_lpc, skip_unless_lpc
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from run import REPO, lpc_cmd, lpc_env, run_lpc, skip_unless_lpc

sys.path.insert(0, os.path.join(REPO, "scripts"))
from lpc_secret_scan import Canary, process_argvs, scan_text  # noqa: E402

IS_WIN = sys.platform.startswith("win")
TEMP_NOTE_WORDS = "temporary link (trycloudflare)"


def _bin_dir_or_why(tmp):
    """A folder with lpws (and lpmail when there is one) for LPC_BIN_DIR, or (None, why)."""
    d = os.environ.get("LPC_E2E_BIN_DIR")
    lpws = os.environ.get("LPC_E2E_LPWS") or (os.path.join(d, "lpws") if d else "")
    if not lpws:
        return None, "set LPC_E2E_LPWS (a real lpws with `hub`) or LPC_E2E_BIN_DIR to run the hub + share + zones cross e2e"
    if not os.path.isfile(lpws):
        return None, "LPC_E2E_LPWS=%s is not a file" % lpws
    r = subprocess.run([lpws], capture_output=True, text=True, timeout=20)
    if "lpws hub" not in (r.stdout + r.stderr):
        return None, "%s has no `lpws hub` (an older build)" % lpws
    b = os.path.join(tmp, "bin")
    os.makedirs(b)
    os.symlink(os.path.abspath(lpws), os.path.join(b, "lpws"))
    mail = os.path.join(os.path.dirname(os.path.abspath(lpws)), "lpmail")
    if os.path.isfile(mail):
        os.symlink(mail, os.path.join(b, "lpmail"))
    return b, None


class _Status503(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _any(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        b = b'{"error":"maintenance"}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    do_GET = do_POST = do_DELETE = do_PUT = _any


class Visitor:
    """A browser on the far side of the tunnel: requests go to the fake cloudflared's listener (the public URL does not resolve).
    Cookies kept by hand (lpws marks visitor cookies Secure: the share address is https)."""

    def __init__(self, port):
        self.port, self.cookies = port, {}

    def call(self, method, path, body=None, raw=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"User-Agent": "Mozilla/5.0 lpc-hsz-e2e"}
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            h["Content-Type"] = "application/json" if raw is None else "text/plain"
        if self.cookies:
            h["Cookie"] = "; ".join("%s=%s" % kv for kv in self.cookies.items())
        h.update(headers or {})
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            b = r.read()
            for k, v in r.getheaders():
                if k.lower() == "set-cookie":
                    m = re.match(r"\s*([^=;\s]+)=([^;]*)", v)
                    if m:
                        if "max-age=0" in v.lower() or not m.group(2):
                            self.cookies.pop(m.group(1), None)
                        else:
                            self.cookies[m.group(1)] = m.group(2)
            try:
                j = json.loads(b.decode() or "{}")
            except ValueError:
                j = b.decode("utf-8", "replace")
            return r.status, j
        finally:
            c.close()

    def pair(self, link):
        return self.call("POST", "/api/pair", {"token": link.split("#token=", 1)[1]})


class Hub:
    """The hub page's own calls (same origin, X-LP-Hub), signed in with the pair link lpc printed."""

    def __init__(self, url):
        self.port = int(re.match(r"http://127\.0\.0\.1:(\d+)/", url).group(1))
        self.base = "http://127.0.0.1:%d" % self.port
        self.cookie = None
        st, j, sc = self.call("POST", "/api/pair", {"token": re.search(r"token=([^&#]+)", url).group(1)})
        if st != 200:
            raise AssertionError("hub pairing: %s %s" % (st, j))
        self.cookie = re.match(r"\s*([^;]+)", sc).group(1)

    def call(self, method, path, body=None, extra=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"Host": "127.0.0.1:%d" % self.port, "Origin": self.base, "X-LP-Hub": "1"}
        if body is not None:
            h["Content-Type"] = "application/json"
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(extra or {})
        try:
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            raw = r.read()
            if r.getheader("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            try:
                j = json.loads(raw.decode() or "{}")
            except ValueError:
                j = raw.decode("utf-8", "replace")
            return r.status, j, r.getheader("Set-Cookie") or ""
        finally:
            c.close()

    def job(self, v):
        """/api/open and friends answer at once or with a job id to wait on."""
        st, j = v
        t0 = time.time()
        while isinstance(j, dict) and j.get("job") and j.get("state") == "working" and time.time() - t0 < 60:
            st, j, _ = self.call("GET", "/api/job?id=" + j["job"])
        return st, j

    def open(self, path, kind):
        st, j, _ = self.call("POST", "/api/open", {"path": path, "kind": kind})
        return self.job((st, j))


def _owner_port_call(port, cookie, method, path, body=None):
    """The owner's browser on the workspace's own port (127.0.0.1)."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h = {"Host": "127.0.0.1:%d" % port, "Origin": "http://127.0.0.1:%d" % port, "X-Lpws": "1", "Cookie": cookie}
    if body is not None:
        h["Content-Type"] = "application/json"
    try:
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw.decode() or "{}"), r.getheader("Set-Cookie") or ""
        except ValueError:
            return r.status, raw.decode("utf-8", "replace"), r.getheader("Set-Cookie") or ""
    finally:
        c.close()


@unittest.skipIf(IS_WIN, "lpws hub/share/zones e2e runs on macOS and Linux (Windows: public CI unit tests)")
@skip_unless_lpc("share", "run")
class HubShareZonesE2E(unittest.TestCase):
    S = {}          # what one step hands the next (one run, in order)

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-hsz-e2e-")
        cls.bin, why = _bin_dir_or_why(cls.tmp)
        if why:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest(why)
        cls.home = os.path.join(cls.tmp, "home")
        cls.proj = os.path.realpath(os.path.join(cls.tmp, "proj"))
        cls.proj2 = os.path.realpath(os.path.join(cls.tmp, "proj2"))
        for d in (cls.home, cls.proj, cls.proj2, os.path.join(cls.tmp, "cf")):
            os.makedirs(d)
        with open(os.path.join(cls.proj, "notes.txt"), "w") as f:
            f.write("hi from the owner\n")
        cls.cfdir = os.path.join(cls.tmp, "cf")
        cls.cfw = os.path.join(cls.tmp, "cloudflared")
        with open(cls.cfw, "w") as f:
            f.write("#!/bin/sh\nexec '%s' '%s' \"$@\"\n" % (sys.executable, os.path.join(REPO, "tests", "lpc_e2e", "fake_cloudflared.py")))
        os.chmod(cls.cfw, 0o755)
        # canaries: a signed-in LogicPacks key and a provider key; neither may show up anywhere
        cls.lpkey = "lpk_hszcanary" + secrets.token_hex(16)
        cls.oakey = "sk-proj-hszcanary" + secrets.token_hex(20)
        cls.canaries = [Canary("LOGICPACKS_API_KEY", cls.lpkey, fixed="lpk_"), Canary("OPENAI_API_KEY", cls.oakey, fixed="sk-proj-")]
        cls.env = lpc_env(cls.home, LPC_BIN_DIR=cls.bin, LPC_CLOUDFLARED=cls.cfw, HSZ_FAKE_CF_DIR=cls.cfdir, LPC_NO_BROWSER="1",
                          LOGICPACKS_API_KEY=cls.lpkey, OPENAI_API_KEY=cls.oakey, SHELL="/bin/sh")
        dead = cls.env["LPC_API_BASE"]
        cls.env.update(LOGICPACKS_BASE_URL=dead, M70_LOGICPACKS_BASE_URL=dead)   # lpws/m70 never reach a real gateway either
        cls.outputs = []              # (where, text) for the secret scan
        cls.share_procs = []
        cls.ps_seen = []

    @classmethod
    def tearDownClass(cls):
        try:
            for p in cls.share_procs:
                if p.poll() is None:
                    p.send_signal(signal.SIGINT)
                    try:
                        p.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        p.kill()
            run_lpc(["stop", "--all", "--json"], cls.env, cls.tmp, timeout=60)
        finally:
            if os.path.basename(cls.tmp).startswith("lpc-hsz-e2e-") and cls.tmp.startswith(tempfile.gettempdir()):
                shutil.rmtree(cls.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def lpc(self, *argv, timeout=60, env=None):
        r = run_lpc(list(argv), env or self.env, self.tmp, timeout=timeout)
        self.outputs.append(("lpc %s (stdout)" % " ".join(argv), r.stdout))
        self.outputs.append(("lpc %s (stderr)" % " ".join(argv), r.stderr))
        return r

    def lpc_json(self, *argv, rc=0, timeout=60, env=None):
        r = self.lpc(*argv, timeout=timeout, env=env)
        self.assertEqual(r.returncode, rc, "lpc %s: rc %d\n%s\n%s" % (" ".join(argv), r.returncode, r.stdout[-800:], r.stderr[-800:]))
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, "--json prints one line: %r" % r.stdout[-800:])
        self.assertNotIn("Traceback", r.stderr)
        return json.loads(lines[0])

    def need(self, *keys):
        for k in keys:
            if k not in self.S:
                self.skipTest("an earlier step failed (no %s)" % k)
        return [self.S[k] for k in keys]

    def start_share(self, folder, as_json=True, env=None, wait=40):
        """`lpc share DIR [--json]` in the background (it runs until stopped); (Popen, first JSON object or the human lines)."""
        argv = lpc_cmd() + ["share", folder] + (["--json"] if as_json else [])
        errp = os.path.join(self.tmp, "share-%d.err" % len(self.share_procs))
        err = open(errp, "w")
        p = subprocess.Popen(argv, env=env or self.env, cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err,
                             text=True, bufsize=1)
        err.close()
        self.share_procs.append(p)
        got, lines, t0 = [None], [], time.time()

        def reader():
            for ln in p.stdout:
                lines.append(ln)
                if as_json and ln.strip().startswith("{") and got[0] is None:
                    got[0] = json.loads(ln)
                if not as_json and ln.startswith("The link lives"):
                    got[0] = list(lines)
        th = threading.Thread(target=reader, daemon=True)
        th.start()
        p.reader = th
        while got[0] is None and time.time() - t0 < wait and p.poll() is None:
            time.sleep(0.05)
        self.outputs.append(("lpc share %s (stdout, first part)" % folder, "".join(lines)))
        with open(errp) as f:
            e = f.read()
        self.outputs.append(("lpc share %s (stderr)" % folder, e))
        self.assertIsNotNone(got[0], "lpc share gave no link within %ds (rc %s)\nstdout %r\nstderr %r" % (wait, p.poll(), "".join(lines)[-800:], e[-800:]))
        return p, got[0], lines, errp

    def cf(self):
        with open(os.path.join(self.cfdir, "cf.json")) as f:
            return json.load(f)

    # ------------------------------------------------------------------ 1. the hub
    def test_01_hub_opens_and_reuses(self):
        t0 = time.perf_counter()
        a = self.lpc_json(self.proj, "--no-open", "--json")
        cold = time.perf_counter() - t0
        for k in ("ok", "kind", "folder", "url", "reused", "pid", "ms", "opened", "command", "exit_code"):
            self.assertIn(k, a)
        self.assertEqual((a["ok"], a["kind"], a["folder"], a["reused"], a["opened"], a["exit_code"]), (True, "hub", self.proj, False, False, 0))
        self.assertRegex(a["url"], r"^http://127\.0\.0\.1:\d+/pair#token=[A-Za-z0-9_-]{16,}")
        b = self.lpc_json(self.proj, "--no-open", "--json")
        self.assertEqual((b["reused"], b["pid"]), (True, a["pid"]))
        self.assertNotEqual(a["url"], b["url"], "each open is a new one-time link")
        self.assertLess(cold, 15.0)
        self.S["hub"] = Hub(b["url"])
        self.S["hub_url"] = a["url"]
        self.assertEqual(Hub(a["url"]).call("GET", "/api/state")[0], 200, "the first link still opens once")

    # ------------------------------------------------------------------ 2. tiles, account, GPU sessions, Spaces, Email
    def test_02_hub_page_tiles_and_account(self):
        hub, = self.need("hub")
        st, html, _ = hub.call("GET", "/")
        self.assertEqual(st, 200)
        src = re.search(r'src="(/h/[^"]+\.js)"', html)
        self.assertIsNotNone(src, "the hub page loads its script")
        st, js, _ = hub.call("GET", src.group(1), extra={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        for tile in ("Spaces", "Email", "Terminal"):
            self.assertIn(tile, js, "hub tile %s" % tile)
        st, s, _ = hub.call("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertEqual(s["account"]["mode"], "own", s["account"])
        self.assertTrue(s["account"].get("offer"), "the page offers sign-in / own keys only when lpc gave the hub its Python: %s" % s["account"])
        self.assertTrue(s["tools"]["lp"])
        self.assertIsInstance(s["gpu"], list)
        # the account line once hubinfo ran: signed in, API down, says so plainly (never a key)
        t0, acct = time.time(), s["account"]
        while "text" in acct and "not answering" not in acct["text"] and time.time() - t0 < 15:
            time.sleep(0.3)
            acct = hub.call("GET", "/api/account?fresh=1" if time.time() - t0 < 1 else "/api/account")[1]
        self.assertIn("not answering", acct.get("text", ""), acct)
        self.assertEqual(acct.get("mode"), "own")

    def test_03_gpu_session_listed_without_commands(self):
        hub, = self.need("hub")
        code = ("import sys; from lp.gpurent import records; "
                "print(records.hub_publish({'id': 'gpu-hsz01', 'provider': 'mock', 'gpu': 'RTX 4090', 'dph': 0.42}))")
        r = subprocess.run([sys.executable, "-c", code], env=self.env, cwd=self.tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        st, s, _ = hub.call("GET", "/api/state")
        g = [x for x in s["gpu"] if x.get("id") == "gpu-hsz01"]
        self.assertEqual(len(g), 1, s["gpu"])
        self.assertEqual(g[0]["title"], "RTX 4090 (mock)")
        self.assertNotIn("argv", g[0])
        self.assertNotIn("stop", g[0])
        os.remove(r.stdout.strip())                 # the rental "ended": gone from the page
        st, s, _ = hub.call("GET", "/api/state")
        self.assertFalse([x for x in s["gpu"] if x.get("id") == "gpu-hsz01"])

    def test_04_spaces_and_email_tiles_answer(self):
        hub, = self.need("hub")
        st, sp, _ = hub.call("GET", "/spaces/api/spaces")
        self.assertEqual(st, 200, sp)
        self.assertTrue(sp.get("ok"), sp)
        self.assertIsInstance(sp.get("spaces"), list)
        self.assertNotIn(sp.get("api"), ("ok", True), "the API is down; Spaces must not claim it synced: %s" % sp)
        st, m = hub.open(self.proj, "mail")
        self.assertNotIn("open this page with lpc", json.dumps(m), "lpc opened the page: the Email tile must work")
        if os.path.exists(os.path.join(self.bin, "lpmail")):
            self.assertEqual(st, 200, m)
            self.assertRegex(m.get("url") or "", r"^http://127\.0\.0\.1:\d+/")
        else:
            self.assertEqual(st, 422, m)
            self.assertIn("lpmail", m.get("error", ""))

    # ------------------------------------------------------------------ 3. share serves the hub's lpws
    def test_05_share_serves_the_hubs_workspace(self):
        hub, = self.need("hub")
        st, o = hub.open(self.proj, "code")
        self.assertEqual(st, 200, o)
        kid = o["kid"]
        self.assertEqual((kid["server"], kid["state"]), ("code", "ready"))
        self.S["code_port"] = kid["port"]
        tok = o["url"].split("#token=", 1)[1]
        st, _, sc = _owner_port_call(kid["port"], "", "GET", "/api/pair?token=" + tok)
        self.assertEqual(st, 200)
        self.S["owner_cookie"] = re.match(r"\s*([^;]+)", sc).group(1)

        p, j, _, errp = self.start_share(self.proj)
        self.S["share_proc"] = p
        for k in ("ok", "url", "mode", "note", "why", "links", "folder"):
            self.assertIn(k, j)
        self.assertEqual((j["ok"], j["mode"], j["folder"]), (True, "quick", self.proj))
        self.assertRegex(j["url"], r"^https://[a-z0-9-]+\.trycloudflare\.com$")
        self.assertIn(TEMP_NOTE_WORDS, j["note"])
        self.assertIn("not answering", j["why"] or "", "API down and signed in: why must say so, got %r" % j["why"])
        self.assertEqual(sorted(j["links"]), ["developer", "viewer"])
        for link in j["links"].values():
            self.assertTrue(link.startswith(j["url"] + "/pair#token="), link)
        self.S["share"] = j
        cf = self.cf()
        self.assertFalse(cf["host_in_argv"], "the Host secret must not be on cloudflared's command line")
        self.assertEqual(cf["url"], j["url"])
        self.S["cf"] = cf
        self.ps_seen.append(process_argvs()[1])       # the process list while the share runs (scanned in step 8)
        # one lpws per folder: the share's workspace server IS the hub's code child
        with open(os.path.join(self.home, ".logicpacks", "share", hashlib.sha256(self.proj.encode()).hexdigest()[:16] + ".json")) as f:
            rec = json.load(f)
        self.assertEqual(rec["port"], self.S["code_port"], "lpc share started a second lpws instead of the hub's (%s)" % rec)
        self.assertEqual(rec["mode"], "quick")

    # ------------------------------------------------------------------ 4. visitors through the tunnel
    def test_06_visitors_roles(self):
        j, cf = self.need("share", "cf")
        anon = Visitor(cf["port"])
        self.assertEqual(anon.call("GET", "/api/me")[0], 401)
        self.assertEqual(anon.call("GET", "/api/me", headers={"X-LP-Share-Role": "developer", "X-Forwarded-Host": "127.0.0.1"})[0], 401)
        self.assertEqual(anon.call("GET", "/__lpm/people/shares")[0], 404, "the owner's people API is not on the tunnel")
        self.assertEqual(anon.call("GET", "/api/me", headers={"Cookie": self.S.get("owner_cookie", "x=y")})[0], 401,
                         "the owner's cookie is nobody through the tunnel")
        v = Visitor(cf["port"])
        st, r = v.pair(j["links"]["viewer"])
        self.assertEqual(st, 200, r)
        self.assertEqual(Visitor(cf["port"]).pair(j["links"]["viewer"])[0], 401, "a link works once")
        st, me = v.call("GET", "/api/me")
        self.assertEqual((st, me.get("owner")), (200, False))
        st, body = v.call("GET", "/api/fs/read?path=notes.txt")
        self.assertEqual(st, 200)
        self.assertIn("hi from the owner", json.dumps(body) if not isinstance(body, str) else body)
        self.assertEqual(v.call("POST", "/api/fs/write?path=notes.txt", raw=b"changed")[0], 403)
        self.assertEqual(v.call("POST", "/api/terms/new", {"cols": 80, "rows": 24}, headers={"X-LP-Share-Role": "developer"})[0], 403)
        with open(os.path.join(self.proj, "notes.txt")) as f:
            self.assertEqual(f.read(), "hi from the owner\n")
        self.S["viewer"] = v

        d = Visitor(cf["port"])
        st, r = d.pair(j["links"]["developer"])
        self.assertEqual(st, 200, r)
        ppl = self.lpc_json("share", self.proj, "--people", "--json")["people"]
        dev = [x for x in ppl if x["name"] == "Developer"]
        self.assertEqual(len(dev), 1, ppl)
        self.assertEqual(set(dev[0]), {"id", "name", "level", "state", "waiting"})
        self.assertTrue(dev[0]["waiting"], dev)
        self.assertEqual(d.call("POST", "/api/terms/new", {"cols": 80, "rows": 24})[0], 403, "no shell before the owner says yes")
        a = self.lpc_json("share", self.proj, "--approve", dev[0]["id"], "--json")
        self.assertEqual(a["approved"], dev[0]["id"])
        st, t = d.call("POST", "/api/terms/new", {"cols": 80, "rows": 24})
        self.assertEqual(st, 200, t)
        self.assertTrue(t.get("id"))
        d.call("POST", "/api/terms/kill", {"id": t["id"]})
        self.S["dev"], self.S["dev_id"] = d, dev[0]["id"]

    # ------------------------------------------------------------------ 5. zones
    def test_07_zones_through_the_tunnel(self):
        d, dev_id, v, port, ck = self.need("dev", "dev_id", "viewer", "code_port", "owner_cookie")
        zones = {"areas": ["coding"], "models": ["hsz-model-a"]}
        st, r, _ = _owner_port_call(port, ck, "POST", "/api/people/zones", {"id": dev_id, "zones": zones})
        self.assertEqual(st, 200, r)
        st, me = d.call("GET", "/api/me")
        self.assertEqual(st, 200)
        blob = json.dumps(me)
        self.assertIn("You can use", blob)
        self.assertIn("hsz-model-a", blob)
        st, ok = d.call("GET", "/api/zones/check?area=coding&model=hsz-model-a")
        self.assertEqual(st, 200, ok)
        self.assertIn("hsz-model-a", ok.get("can_use", ""))
        st, no = d.call("GET", "/api/zones/check?area=coding&model=hsz-model-b")
        self.assertEqual(st, 403, no)
        self.assertIn("You can use", no.get("error", ""), "a model outside the zones says what they can use")
        self.assertIn("hsz-model-a", no.get("error", ""))
        refused = [("coding", "hsz-model-b"), ("gpu", ""), ("studio", "")]
        for area, model in refused[1:]:
            st, no = d.call("GET", "/api/zones/check?area=%s" % area)
            self.assertEqual(st, 403, (area, no))
            self.assertEqual(no.get("code"), "zone", no)
            self.assertRegex(no.get("error", ""), r"^The owner did not share .+ with you\.", "a plain sentence: %s" % no)
        st, no = v.call("GET", "/api/zones/check?area=coding")
        self.assertEqual(st, 403, "a viewer has no coding AI: %s" % no)
        # the owner's page (the hub's lpws) and lpc share see the same person, with the refusals counted
        st, sh, _ = _owner_port_call(port, ck, "GET", "/__lpm/people/shares")
        self.assertEqual(st, 200)
        me_there = [x for x in sh["invites"] if x.get("id") == dev_id]
        self.assertEqual(len(me_there), 1, sh)
        self.assertGreaterEqual(me_there[0].get("blocked") or 0, len(refused), me_there[0])
        self.assertIn("hsz-model-a", me_there[0].get("can_use", ""))
        ids = {x["id"] for x in self.lpc_json("share", self.proj, "--people", "--json")["people"]}
        self.assertIn(dev_id, ids)

    # ------------------------------------------------------------------ 6. invite, kick, stop
    def test_08_invite_kick_stop(self):
        j, cf, d, dev_id, p = self.need("share", "cf", "dev", "dev_id", "share_proc")
        inv = self.lpc_json("share", self.proj, "--invite", "viewer", "--name", "Late Viewer", "--json")
        link = inv["links"]["viewer"]
        self.assertTrue(link.startswith(j["url"] + "/pair#token="))
        self.assertEqual(Visitor(cf["port"]).pair(link)[0], 200)
        k = self.lpc_json("share", self.proj, "--kick", dev_id, "--json")
        self.assertEqual(k["removed"], dev_id)
        self.assertEqual(d.call("GET", "/api/me")[0], 401, "a removed developer is out at once")
        again = self.lpc("share", self.proj, "--json")
        self.assertEqual(again.returncode, 8, "a second share of the same folder is a conflict (exit 8): %s" % again.stderr)
        self.assertIn("shared already", again.stdout + again.stderr)

        s = self.lpc_json("share", self.proj, "--stop", "--json")
        self.assertIs(s["stopped"], True)
        try:
            p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.fail("lpc share did not end after --stop")
        t0 = time.time()
        while time.time() - t0 < 10:
            try:
                os.kill(cf["pid"], 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail("cloudflared still runs after --stop")
        with self.assertRaises(OSError):
            Visitor(cf["port"]).call("GET", "/healthz")
        s2 = self.lpc_json("share", self.proj, "--stop", "--json")
        self.assertIs(s2["stopped"], False)
        nope = self.lpc("share", self.proj, "--people", "--json")
        self.assertEqual(nope.returncode, 6, "--people with no share is not_found (exit 6): %s" % nope.stdout)
        # the hub's lpws keeps running: the share was a guest on it
        hub, = self.need("hub")
        st, s, _ = hub.call("GET", "/api/state")
        kids = [x for x in s["children"] if x.get("server") == "code" and x.get("path") == self.proj]
        self.assertTrue(kids and kids[0]["state"] == "ready" and kids[0]["port"] == self.S["code_port"], s["children"])
        st, _, _ = _owner_port_call(self.S["code_port"], self.S["owner_cookie"], "GET", "/api/me")
        self.assertEqual(st, 200, "the owner is still signed in on the hub's lpws")

    # ------------------------------------------------------------------ 7. the API says 503: human mode
    def test_09_api_503_share_in_human_mode(self):
        self.need("hub")
        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
        srv = S(("127.0.0.1", 0), _Status503)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        env = dict(self.env, LPC_API_BASE=base, LP_REGISTRY=base, LP_GATEWAY=base, LP_AI_URL=base + "/ai/v1", LOGICPACKS_BASE_URL=base)
        p, first, lines, errp = self.start_share(self.proj2, as_json=False, env=env)
        text = "".join(first)
        self.assertIn(TEMP_NOTE_WORDS, text)
        # human mode says why there is no link of ours: the API's own short reason when its 503 body has one (the fake's
        # {"error":"maintenance"} shows as "(maintenance)", by design), else "not answering"
        self.assertRegex(text, r"not answering|\(maintenance\)", "human mode says why there is no link of ours: %r" % text)
        self.assertRegex(text, r"Sharing %s at https://[a-z0-9-]+\.trycloudflare\.com" % re.escape(self.proj2))
        self.assertRegex(text, r"viewer\s+https://")
        self.assertNotIn("503", text, "no raw status codes for people")
        self.ps_seen.append(process_argvs()[1])
        p.send_signal(signal.SIGINT)
        try:
            rc = p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
            self.fail("Ctrl-C did not end lpc share")
        p.reader.join(10)                         # the reader thread has the rest of stdout
        rest = "".join(lines)[len(text):]
        self.outputs.append(("lpc share proj2 (stdout, end)", rest))
        self.assertEqual(rc, 0)
        self.assertIn("Share ended.", rest)
        with open(errp) as f:
            e = f.read()
        self.outputs.append(("lpc share proj2 (stderr, end)", e))
        self.assertNotIn("Traceback", e)

    # ------------------------------------------------------------------ 8. no secrets anywhere
    def test_10_no_secret_printed_or_on_a_command_line(self):
        self.need("hub")
        cf = self.S.get("cf") or {}
        texts = list(self.outputs)
        for rel in ("run/hub.log", "share/cloudflared.log"):
            pth = os.path.join(self.home, ".logicpacks", rel)
            if os.path.isfile(pth):
                with open(pth, encoding="utf-8", errors="replace") as f:
                    texts.append((rel, f.read()))
        texts.append(("cloudflared argv", " ".join(cf.get("argv") or [])))
        for i, rows in enumerate(self.ps_seen):
            self.assertTrue(rows, "the process list could not be read")
            texts.append(("process list #%d" % i, "\n".join("%s %s" % r for r in rows)))
        cans = list(self.canaries)
        if cf.get("host"):
            cans.append(Canary("share Host secret", cf["host"].split(".")[0], fixed=""))
        if self.S.get("owner_cookie"):
            cans.append(Canary("owner sign-in", self.S["owner_cookie"].split("=", 1)[1], fixed=""))
        found = []
        for where, text in texts:
            found += scan_text(text or "", cans, where=where, patterns=True)
        self.assertEqual(found, [], "secrets leaked: %s" % [dict(f) for f in found])
        self.assertTrue(any(w.startswith("lpc share") for w, _ in texts) and self.ps_seen, "the scan covered the share and the process list")


if __name__ == "__main__":
    unittest.main(verbosity=2)
