"""lpc share: the invite token -> person id handoff (M7 transport -> M13 people/zones), end to end with the REAL lpws.

    python3 -m unittest tests.lpc_e2e.test_share_identity -v

What runs for real: the lpws binary (`lpws serve --local` started by `lpc code`, and `lpws hub` started by `lpc`), the lpc commands
as subprocesses (`lpc`, `lpc code`, `lpc share --json`, `lpc share --people/--approve/--invite --json`). What is fake, all on
127.0.0.1 (no real tunnel, no Cloudflare, no LogicPacks API, nothing paid):
  * cloudflared: a small script given to lpc as LPC_CLOUDFLARED. Like the real one it reads TUNNEL_URL / TUNNEL_HTTP_HOST_HEADER /
    TUNNEL_TOKEN from its environment, prints a trycloudflare URL (quick mode) and "Registered tunnel connection", and then proxies a
    local "public" port to lpws's share port with the secret Host header, adding Cloudflare's cf-ray / cf-connecting-ip / cdn-loop
    headers and passing every visitor header through (so forged X-LP-Share-* headers reach lpws, as they would through Cloudflare).
  * the LogicPacks API (named mode): POST /v1/share/tunnels mints a named tunnel <name>-lpc.example.test; DELETE on stop.
Two scenarios, each in its own temp HOME / LP_HOME:
  quick  the API is off (LPC_API_OFF=1): a quick tunnel and the plain temporary-link note
  named  signed in (a test key) and the fake API answers: a named tunnel on our domain, its token only in cloudflared's environment
Then, through the tunnel: a viewer and a developer open their one-time invite links; lpws's /api/me shows each one's person id
(the `guest:<pid>:<name>` client label, the same id `lpc share --people` lists), role, level, zones and "You can use"; forged
X-LP-Share-Id / -Role / -Access / -Zones headers change nothing; the developer is a viewer with no shell until the owner runs
`lpc share --approve <id>`; then the shell opens and the zones the owner set show on their /api/me.

The lpws binary: LPC_E2E_LPWS=<path>, else LPC_BIN_DIR/lpws, else the pinned release bin-v<BIN_VERSION> for this OS/arch, downloaded
once (sha256 against the release manifest) into <tmp>/lpc-e2e-bin-<version>/ and re-hashed on every run.
"""
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

IS_WIN = os.name == "nt"
SHARE_DOMAIN = "example.test"
TMP_PREFIX = "lpc-share-identity-"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ------------------------------------------------------------------ the real lpws binary
def lpws_binary():
    """(path, how) of a real lpws, or (None, why)."""
    p = os.environ.get("LPC_E2E_LPWS")
    if p:
        return (p, "LPC_E2E_LPWS") if os.path.isfile(p) else (None, "LPC_E2E_LPWS=%s is not a file" % p)
    d = os.environ.get("LPC_BIN_DIR")
    if d and os.path.isfile(os.path.join(d, "lpws")):
        return os.path.join(d, "lpws"), "LPC_BIN_DIR"
    from lp.lpc import binaries
    ver = binaries.BIN_VERSION
    k = binaries.key("lpws")
    cache = os.path.join(tempfile.gettempdir(), "lpc-e2e-bin-%s" % ver)
    dest = os.path.join(cache, binaries.exe("lpws"))
    want = os.path.join(cache, "lpws.sha256")
    try:
        if os.path.isfile(dest) and os.path.isfile(want):
            with open(dest, "rb") as f, open(want) as w:
                if hashlib.sha256(f.read()).hexdigest() == w.read().strip():
                    return dest, "bin-v%s (cached, sha256 ok)" % ver
        m = json.loads(binaries._read_url(binaries.manifest_url(ver), timeout=20))
        binaries.check_manifest(m)
        e = m["files"].get(k)
        if not e:
            return None, "bin-v%s has no %s" % (ver, k)
        binaries.download_verified(binaries._join(binaries.manifest_url(ver), e["url"]), dest, e["sha256"], e["size"])
        with open(want, "w") as f:
            f.write(e["sha256"].lower())
        return dest, "bin-v%s (downloaded, sha256 ok)" % ver
    except Exception as x:   # offline, no release: the test says so and skips
        return None, "could not get lpws bin-v%s: %s" % (ver, x)


# ------------------------------------------------------------------ fake cloudflared (a script lpc runs as LPC_CLOUDFLARED)
FAKE_CLOUDFLARED = r'''#!%(py)s
"""Fake cloudflared for lpc tests: env TUNNEL_URL / TUNNEL_HTTP_HOST_HEADER / TUNNEL_TOKEN like the real one; proxies a local port."""
import hashlib, http.client, json, os, secrets, signal, sys, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

up = urllib.parse.urlparse(os.environ["TUNNEL_URL"])
host = os.environ["TUNNEL_HTTP_HOST_HEADER"]
tok = os.environ.get("TUNNEL_TOKEN") or ""
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te", "trailer", "host", "content-length"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _do(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        h = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        h.update({"Host": host, "cf-ray": secrets.token_hex(8) + "-FAKE", "cf-connecting-ip": "203.0.113.7", "cdn-loop": "cloudflare",
                  "x-forwarded-for": "203.0.113.7", "x-forwarded-proto": "https"})
        if body is not None:
            h["Content-Length"] = str(len(body))
        try:
            c = http.client.HTTPConnection(up.hostname, up.port, timeout=30)
            c.request(self.command, self.path, body=body, headers=h)
            r = c.getresponse()
            data = r.read()
            st, hdrs = r.status, r.getheaders()
            c.close()
        except OSError as e:
            data, st, hdrs = ("fake cloudflared: origin unreachable: %%s" %% e).encode(), 502, []
        self.send_response(st)
        for k, v in hdrs:
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _do


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
state = {"pid": os.getpid(), "port": srv.server_address[1], "mode": "named" if tok else "quick", "argv": sys.argv[1:],
         "target": os.environ["TUNNEL_URL"], "host_header_set": bool(host),
         "token_sha256": hashlib.sha256(tok.encode()).hexdigest() if tok else None}
sp = os.environ["FAKE_CF_STATE"]
with open(sp + ".tmp", "w") as f:
    json.dump(state, f)
os.replace(sp + ".tmp", sp)
signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
if not tok:
    sys.stderr.write("INF Requesting new quick Tunnel on trycloudflare.com...\n")
    sys.stderr.write("INF |  https://fake-%%s.trycloudflare.com  |\n" %% secrets.token_hex(4))
sys.stderr.write("INF Registered tunnel connection connIndex=0 location=fake protocol=quic\n")
sys.stderr.flush()
srv.serve_forever()
'''


# ------------------------------------------------------------------ fake LogicPacks API (named tunnels)
class FakeApi:
    def __init__(self, key):
        self.key = key
        self.calls = []            # (method, path, authorized)
        self.tunnels = {}          # id -> {token, hostname, deleted, beats}
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def js(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                p = self.path.split("?", 1)[0]
                ok = self.headers.get("Authorization") == "Bearer " + me.key
                me.calls.append((self.command, p, ok))
                if p == "/v1/health":
                    return self.js(200, {"ok": True})
                if not ok:
                    return self.js(401, {"error": "sign in"})
                if p == "/v1/lpc/account" and self.command == "GET":
                    return self.js(200, {"handle": "lpqa_share_e2e", "plan": "access", "credits": {"ai_usd": 1.0}, "keys": []})
                if p == "/v1/share/tunnels" and self.command == "POST":
                    try:
                        label = (json.loads(raw.decode() or "{}").get("label") or "workspace")
                    except ValueError:
                        return self.js(400, {"error": "json"})
                    slug = "".join(c if c.isalnum() else "-" for c in label.lower())[:20].strip("-") or "ws"
                    tid = "tun_" + secrets.token_hex(6)
                    t = {"id": tid, "token": "fake-tunnel-token-" + secrets.token_urlsafe(24),
                         "hostname": "%s-%s-lpc.%s" % (slug, secrets.token_hex(2), SHARE_DOMAIN), "deleted": False, "beats": 0}
                    me.tunnels[tid] = t
                    return self.js(200, {k: t[k] for k in ("id", "token", "hostname")})
                parts = p.strip("/").split("/")
                if len(parts) >= 4 and parts[:3] == ["v1", "share", "tunnels"] and parts[3] in me.tunnels:
                    t = me.tunnels[parts[3]]
                    if self.command == "DELETE" and len(parts) == 4:
                        t["deleted"] = True
                        return self.js(200, {"ok": True})
                    if self.command == "POST" and parts[4:] == ["beat"]:
                        t["beats"] += 1
                        return self.js(200, {"ok": True})
                return self.js(404, {"error": "not found"})

            do_GET = do_POST = do_DELETE = _do

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ------------------------------------------------------------------ a visitor's browser (through the fake tunnel)
class Visitor:
    def __init__(self, base):
        self.base = base
        self.cookies = {}

    def req(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"User-Agent": "Mozilla/5.0 lpc-share-identity-e2e", "Content-Type": "application/json"}
        if self.cookies:
            h["Cookie"] = "; ".join("%s=%s" % kv for kv in self.cookies.items())
        h.update(headers or {})
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(r, timeout=30) as resp:
                st, b, hs = resp.status, resp.read(), resp.headers.get_all("Set-Cookie") or []
        except urllib.error.HTTPError as e:
            with e:
                st, b, hs = e.code, e.read(), e.headers.get_all("Set-Cookie") or []
        for sc in hs:
            nv = sc.split(";", 1)[0]
            if "=" in nv:
                k, v = nv.split("=", 1)
                if v:
                    self.cookies[k.strip()] = v.strip()
                else:
                    self.cookies.pop(k.strip(), None)
        return st, b

    def j(self, method, path, body=None, headers=None):
        st, b = self.req(method, path, body, headers)
        try:
            return st, json.loads(b.decode() or "{}")
        except ValueError:
            return st, {}


FORGED = {"X-LP-Share-Role": "developer", "X-LP-Share-Access": "yolo", "X-LP-Share-Id": "forged0000id",
          "X-LP-Share-Zones": json.dumps({"areas": ["coding", "studio", "gpu", "compute"]}), "X-Forwarded-Host": "127.0.0.1"}
DEV_ZONES = {"areas": ["coding", "gpu"], "models": ["gpt-4o-mini"], "gpus": ["RTX 4090"]}


def _tok(link):
    return link.split("#token=", 1)[1]


def _pid_of(label):
    """lpws's people_local::pid_of: guest:<pid>:<name> or share:<pid>."""
    for pre in ("guest:", "share:"):
        if (label or "").startswith(pre):
            return label[len(pre):].split(":", 1)[0] or None
    return None


@unittest.skipIf(IS_WIN, "the fake cloudflared is a #! script; Windows runs tests/e2e_lpc_share.py-style checks in CI")
class ShareIdentityE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lpws, how = lpws_binary()
        if not cls.lpws:
            raise unittest.SkipTest("no real lpws: " + how)
        sys.stderr.write("lpws: %s (%s)\n" % (cls.lpws, how))

    # ---------------------------------------------------------------- scaffolding
    def _setup(self, mode):
        self.tmp = tempfile.mkdtemp(prefix=TMP_PREFIX + mode + "-")
        t = self.tmp
        self.home, self.userhome, self.bindir = (os.path.join(t, n) for n in ("lphome", "home", "bin"))
        self.folder = os.path.join(t, "proj-" + mode)
        for d in (self.home, self.userhome, self.bindir, self.folder):
            os.makedirs(d)
        with open(os.path.join(self.folder, "hello.txt"), "w") as f:
            f.write("hi from the owner\n")
        os.symlink(self.lpws, os.path.join(self.bindir, "lpws"))
        self.cf = os.path.join(self.bindir, "cloudflared")
        with open(self.cf, "w") as f:
            f.write(FAKE_CLOUDFLARED % {"py": sys.executable})
        os.chmod(self.cf, 0o755)
        self.cf_state = os.path.join(t, "fake-cloudflared.json")
        dead = "http://127.0.0.1:%d" % _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LP_", "LPC_", "M70_", "LOGICPACKS_", "TUNNEL_"))
               and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
        env.update({"HOME": self.userhome, "LP_HOME": self.home, "LP_MASTER_BACKEND": "file", "LPC_BIN_DIR": self.bindir,
                    "LPC_NO_FETCH": "1", "LPC_MANIFEST_URL": dead + "/manifest.json", "LPC_NO_BROWSER": "1", "LP_NO_BROWSER": "1",
                    "LPC_CLOUDFLARED": self.cf, "FAKE_CF_STATE": self.cf_state, "LPC_API_TIMEOUT": "2",
                    "HTTP_PROXY": dead, "HTTPS_PROXY": dead, "http_proxy": dead, "https_proxy": dead,
                    "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                    "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        self.api = None
        if mode == "quick":
            env["LPC_API_OFF"] = "1"
        else:
            self.key = "lpk_test_" + secrets.token_urlsafe(24)   # a test key for the fake API only
            self.api = FakeApi(self.key)
            env.update({"LPC_API_BASE": self.api.url, "LOGICPACKS_API_KEY": self.key})
        self.env = env
        self.share_proc = None
        self.hub_pid = None
        self.addCleanup(self._teardown)

    def _teardown(self):
        p = self.share_proc
        if p is not None and p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        for s in (self.share_proc.stdout, self.share_proc.stderr) if self.share_proc else ():
            try:
                s.close()
            except Exception:
                pass
        try:
            self.lpc("stop", "--all", "--json", timeout=30)
        except Exception:
            pass
        # `lpc stop --all` misses a hub under LP_HOME on this base (cmd_hub.hub_dir reads $HOME/.logicpacks/hub, lpws hub writes
        # $LP_HOME/hub; fixed on lpc/wf-hub-lock-lphome): stop the hub and the fake cloudflared we started ourselves, by pid, only
        # while their command line still names our temp folder.
        for pid in (self.hub_pid, self._cf_state().get("pid")):
            if pid and self._ours(pid):
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except OSError:
                    pass
        if self.api:
            self.api.close()
        t = self.tmp
        if os.path.basename(t).startswith(TMP_PREFIX) and os.path.dirname(os.path.realpath(t)) == os.path.realpath(tempfile.gettempdir()):
            shutil.rmtree(t, ignore_errors=True)

    def _ours(self, pid):
        r = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="], capture_output=True, text=True)
        return r.returncode == 0 and (self.tmp in r.stdout or os.path.realpath(self.tmp) in r.stdout)

    def lpc(self, *args, timeout=60):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), env=self.env, cwd=self.tmp, capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r

    def lpc_json(self, *args, timeout=60):
        r = self.lpc(*args, timeout=timeout)
        self.assertEqual(r.returncode, 0, "lpc %s exited %d: %s %s" % (" ".join(args), r.returncode, r.stdout[-800:], r.stderr[-800:]))
        lines = [ln for ln in r.stdout.splitlines() if ln.strip().startswith("{")]
        self.assertTrue(lines, "lpc %s printed no JSON: %r" % (" ".join(args), r.stdout[-400:]))
        return json.loads(lines[-1])

    def _cf_state(self):
        try:
            with open(self.cf_state) as f:
                return json.load(f)
        except (OSError, ValueError, AttributeError):
            return {}

    def start_share(self):
        """`lpc share DIR --json` as a long-running subprocess; its first JSON line."""
        self.share_proc = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "share", self.folder, "--json"], env=self.env,
                                           cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True)
        got = {}

        def read():
            for ln in self.share_proc.stdout:
                if ln.strip().startswith("{"):
                    got["j"] = json.loads(ln)
                    return
        th = threading.Thread(target=read, daemon=True)
        th.start()
        th.join(90)
        if "j" not in got:
            err = ""
            if self.share_proc.poll() is not None:
                err = self.share_proc.stderr.read()[-1500:]
            self.fail("lpc share --json gave no JSON within 90 s (exit %s): %s" % (self.share_proc.poll(), err))
        return got["j"]

    def owner_cookie(self, port, state):
        """The owner's sign-in on the owner's port (what the laptop's own browser gets by pairing)."""
        r = subprocess.run([self.lpws, "pair", "--state", state, "--label", "owner", "--ttl", "60"], capture_output=True, text=True,
                           timeout=10)
        tok = r.stdout.strip().splitlines()[-1]
        v = Visitor("http://127.0.0.1:%d" % port)
        st, _ = v.req("GET", "/api/pair?token=" + tok, headers={"Host": "127.0.0.1:%d" % port, "Origin": "http://127.0.0.1:%d" % port,
                                                                  "X-Lpws": "1"})
        self.assertEqual(st, 200, "owner pairing on the owner's port")
        return v

    # ---------------------------------------------------------------- the scenario
    def _run(self, mode):
        self._setup(mode)
        # the hub and the coding workspace, as the person starts them
        hub = self.lpc_json(self.folder, "--no-open", "--json")
        self.assertEqual(hub.get("kind"), "hub", hub)
        self.hub_pid = hub.get("pid")
        hub_port = int(hub["url"].split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open("http://127.0.0.1:%d/healthz" % hub_port, timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b'"hub"', r.read())
        code = self.lpc_json("code", self.folder, "--no-open", "--json")
        code_port = int(code.get("port") or code["url"].split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])

        s = self.start_share()
        self.assertTrue(s.get("ok"), s)
        self.assertEqual(s["mode"], mode, s)
        self.assertEqual(os.path.realpath(s["folder"]), os.path.realpath(self.folder))
        cf = self._cf_state()
        self.assertEqual(cf.get("mode"), mode, cf)
        self.assertTrue(cf.get("host_header_set"))
        if mode == "quick":
            from lp.lpc import share as share_mod
            self.assertRegex(s["url"], r"^https://fake-[0-9a-f]+\.trycloudflare\.com$")
            self.assertEqual(s["note"], share_mod.TEMP_NOTE, "the plain temporary-link note")
            self.assertEqual(self.api, None)
        else:
            (tid, t), = self.api.tunnels.items()
            self.assertEqual(s["url"], "https://" + t["hostname"])
            self.assertTrue(t["hostname"].endswith("-lpc." + SHARE_DOMAIN), t["hostname"])
            self.assertIsNone(s["note"])
            self.assertEqual(cf["token_sha256"], hashlib.sha256(t["token"].encode()).hexdigest(),
                             "cloudflared got the minted tunnel token (in its environment)")
            self.assertFalse(any(t["token"] in a for a in cf["argv"]), "tunnel token never on cloudflared's command line")
            self.assertIn(("POST", "/v1/share/tunnels", True), self.api.calls, "minted with the account key")
        # lpc share reused the coding workspace `lpc code` started (one lpws per folder)
        from lp.lpc import share as share_mod
        with open(os.path.join(self.home, "share", share_mod.key(share_mod.folder_of(self.folder)) + ".json")) as f:
            rec = json.load(f)
        self.assertEqual(rec["port"], code_port, "share runs on the folder's own lpws")
        self.assertTrue(cf["target"].startswith("http://127.0.0.1:") and int(cf["target"].rsplit(":", 1)[1]) != code_port,
                        "cloudflared points at the share port, never the owner's port")

        links = s["links"]
        self.assertEqual(sorted(links), ["developer", "viewer"], links)
        for l in links.values():
            self.assertTrue(l.startswith(s["url"] + "/pair#token="), l)
        pub = "http://127.0.0.1:%d" % cf["port"]     # the fake tunnel's "public" side

        # a stranger, and forged headers with no sign-in
        anon = Visitor(pub)
        self.assertEqual(anon.j("GET", "/api/me")[0], 401)
        self.assertEqual(anon.j("GET", "/api/me", headers=FORGED)[0], 401, "forged share headers are no sign-in")

        # ---- viewer: token -> person id
        v = Visitor(pub)
        st, j = v.j("POST", "/api/pair", {"token": _tok(links["viewer"])})
        self.assertEqual(st, 200, (st, j))
        self.assertEqual(Visitor(pub).j("POST", "/api/pair", {"token": _tok(links["viewer"])})[0], 401, "one-time link")
        people = {p["name"]: p for p in self.lpc_json("share", self.folder, "--people", "--json")["people"]}
        self.assertEqual(set(people), {"Viewer", "Developer"}, people)
        vid, did = people["Viewer"]["id"], people["Developer"]["id"]
        self.assertNotEqual(vid, did)
        self.assertEqual((people["Viewer"]["level"], people["Viewer"]["state"], people["Viewer"]["waiting"]), ("viewer", "active", False))
        self.assertEqual(people["Developer"]["state"], "pending", "the developer has not opened their link yet")

        st, me = v.j("GET", "/api/me")
        self.assertEqual(st, 200, (st, me))
        self.assertIs(me["owner"], False)
        self.assertEqual(_pid_of(me["client"]["label"]), vid, "viewer's /api/me carries the person id from the invite")
        self.assertEqual(me["client"]["label"], "guest:%s:Viewer" % vid)
        self.assertEqual(me["role"], "viewer")
        self.assertIsNone(me["zones"])
        self.assertEqual(me["can_use"], "You can look at the files, chats and terminals.")
        base_me = {k: me[k] for k in ("client", "owner", "role", "level", "zones", "can_use")}
        st, me2 = v.j("GET", "/api/me", headers=FORGED)
        self.assertEqual(st, 200)
        self.assertEqual({k: me2[k] for k in base_me}, base_me, "forged X-LP-Share-* headers change nothing")
        st, b = v.req("GET", "/api/fs/read?path=hello.txt")
        self.assertEqual(st, 200)
        self.assertIn(b"hi from the owner", b)
        self.assertEqual(v.req("POST", "/api/fs/write?path=hello.txt", raw=b"changed", headers=dict(FORGED, **{"Content-Type": "text/plain"}))[0], 403)
        self.assertEqual(v.j("POST", "/api/terms/new", {"cols": 80, "rows": 24}, headers=FORGED)[0], 403, "no shell for a viewer, forged or not")

        # ---- developer: token -> person id, waits for the owner
        d = Visitor(pub)
        st, j = d.j("POST", "/api/pair", {"token": _tok(links["developer"])})
        self.assertEqual(st, 200, (st, j))
        people = {p["id"]: p for p in self.lpc_json("share", self.folder, "--people", "--json")["people"]}
        self.assertTrue(people[did]["waiting"], people[did])
        self.assertEqual(people[did]["level"], "developer")
        st, me = d.j("GET", "/api/me")
        self.assertEqual(st, 200)
        self.assertEqual(me["client"]["label"], "guest:%s:Developer" % did)
        self.assertEqual(me["role"], "viewer", "a developer not let in yet is a viewer")
        self.assertEqual(me["can_use"], "You can look until the owner lets you in.")
        self.assertIsNone(me["zones"])
        self.assertEqual(d.j("POST", "/api/terms/new", {"cols": 80, "rows": 24})[0], 403, "waiting developer: no shell")
        self.assertEqual(d.j("POST", "/api/terms/new", {"cols": 80, "rows": 24}, headers=FORGED)[0], 403, "waiting developer: forged headers, no shell")
        self.assertEqual(d.req("POST", "/api/fs/write?path=dev.txt", raw=b"x", headers={"Content-Type": "text/plain"})[0], 403)
        st, me2 = d.j("GET", "/api/me", headers=dict(FORGED, **{"X-LP-Share-Id": vid}))
        self.assertEqual((me2["client"]["label"], me2["role"]), (me["client"]["label"], "viewer"), "another person's id in a header changes nothing")

        # the owner narrows the developer's zones (owner's port, the People panel's call) and lets them in
        owner = self.owner_cookie(code_port, rec["state"])
        oh = {"Host": "127.0.0.1:%d" % code_port, "Origin": "http://127.0.0.1:%d" % code_port, "X-Lpws": "1"}
        st, j = owner.j("POST", "/__lpm/people/shares/%s/zones" % did, {"zones": DEV_ZONES}, headers=oh)
        self.assertEqual(st, 200, (st, j))
        self.assertEqual(self.lpc_json("share", self.folder, "--approve", did, "--json").get("approved"), did)
        st, me = d.j("GET", "/api/me")
        self.assertEqual(st, 200)
        self.assertEqual(me["client"]["label"], "guest:%s:Developer" % did)
        self.assertEqual(me["role"], "developer")
        self.assertEqual(me["zones"], DEV_ZONES, "the owner's zones for this person reach their /api/me")
        self.assertEqual(me["can_use"], "You can use: files, terminal, the coding AI (gpt-4o-mini), GPUs (RTX 4090).")
        st, me2 = d.j("GET", "/api/me", headers=FORGED)
        self.assertEqual((me2["role"], me2["zones"], me2["client"]), (me["role"], me["zones"], me["client"]), "forged zones change nothing")
        st, j = d.j("POST", "/api/terms/new", {"cols": 80, "rows": 24})
        self.assertEqual(st, 200, (st, j))
        self.assertTrue(j.get("id"))
        d.j("POST", "/api/terms/kill", {"id": j["id"]})
        st, _ = d.req("POST", "/api/fs/write?path=dev.txt", raw=b"from dev", headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 200)
        with open(os.path.join(self.folder, "dev.txt"), "rb") as f:
            self.assertEqual(f.read(), b"from dev")
        # the viewer is still a viewer (the approve was for one person id only)
        st, me = v.j("GET", "/api/me")
        self.assertEqual((me["role"], _pid_of(me["client"]["label"])), ("viewer", vid))

        # ---- one more invite while the share runs: a new person id, same handoff
        more = self.lpc_json("share", self.folder, "--invite", "viewer", "--name", "Second", "--json")["links"]["viewer"]
        self.assertTrue(more.startswith(s["url"] + "/pair#token="), more)
        v2 = Visitor(pub)
        self.assertEqual(v2.j("POST", "/api/pair", {"token": _tok(more)})[0], 200)
        people = {p["name"]: p for p in self.lpc_json("share", self.folder, "--people", "--json")["people"]}
        st, me = v2.j("GET", "/api/me")
        self.assertEqual(me["client"]["label"], "guest:%s:Second" % people["Second"]["id"])
        self.assertNotIn(people["Second"]["id"], (vid, did))

        # ---- the owner's pairing never works through the tunnel; the owner's port refuses Cloudflare's headers
        r = subprocess.run([self.lpws, "pair", "--state", rec["state"], "--label", "owner", "--ttl", "60"], capture_output=True, text=True, timeout=10)
        self.assertEqual(Visitor(pub).j("POST", "/api/pair", {"token": r.stdout.strip().splitlines()[-1]})[0], 403)
        self.assertEqual(Visitor("http://127.0.0.1:%d" % code_port).req("GET", "/healthz", headers={"cf-ray": "x", "cdn-loop": "cloudflare"})[0], 403)

        # ---- kick: the person id's sign-in ends
        self.lpc_json("share", self.folder, "--kick", did, "--json")
        self.assertEqual(d.j("GET", "/api/me")[0], 401)

        # ---- stop: cloudflared ends; named: the API tunnel is deleted
        self.share_proc.send_signal(signal.SIGTERM)
        self.share_proc.wait(timeout=30)
        t0 = time.time()
        while time.time() - t0 < 10:
            try:
                os.kill(cf["pid"], 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail("fake cloudflared still running after the share stopped")
        if mode == "named":
            self.assertTrue(self.api.tunnels[tid]["deleted"], "named tunnel deleted on stop")
        self.assertFalse(os.path.exists(os.path.join(rec["state"], "share-url")))

    def test_quick_tunnel_identity(self):
        self._run("quick")

    def test_named_tunnel_identity(self):
        self._run("named")


if __name__ == "__main__":
    unittest.main()
