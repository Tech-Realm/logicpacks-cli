"""End to end: `lpc share` (the real command, `python -m lp.lpc.main share`) against the real LogicPacks API handlers for share
links (lpd: deployd/lpdeploy.py + deployd/mtunnel.py, on a throwaway database) and a local fake Cloudflare API. No hosted server, no real
Cloudflare, no real tunnel, no money.

  1. named: lpc (signed in as a QA account of the throwaway lpd) asks lpd for a link; lpd's mtunnel makes the tunnel + CNAME at the
     fake Cloudflare and hands the run token once; lpc starts cloudflared (a stand-in that presents that token to the fake edge and
     reaches lpws's share port with the secret Host) and prints the <name>-lpc.example.test link. --stop removes the tunnel at
     lpd and Cloudflare.
  2. --domain: the tunnel + CNAME in the person's own Cloudflare account (lp/lpc/conn.py with CLOUDFLARE_API_TOKEN), removed on stop.
  3. degrading: API down / lpd's Cloudflare down / not signed in -> a temporary link and a plain why; Cloudflare unreachable or the
     DNS name taken with --domain, or cloudflared unable to connect -> a plain error and lpc's documented non-zero exit.
  Everywhere: --json is one object on stdout; no token (LogicPacks key, either Cloudflare token, a tunnel run token) in stdout,
  stderr, the --json, cloudflared's command line or lpc's state files.

lpd comes from LPC_E2E_LPD_DEPLOYD (a deployd folder), else deployd/mtunnel.py in this checkout, else the lpc/api branch of this
repo (git archive of its deployd/*.py into a temp dir). The test skips when none is there (the public export) or lpd cannot run on
this OS. lpws is a stand-in (share_fakes/fake_lpws.py); LPC_E2E_LPWS=/path/to/lpws uses a real one.
"""
import hashlib
import http.server
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FAKES = os.path.join(HERE, "share_fakes")
IS_WIN = sys.platform.startswith("win")

LPD_CF_TOKEN = "lpdcf-" + secrets.token_urlsafe(24)       # lpd's narrow Cloudflare token (only in lpd's env)
USER_CF_TOKEN = "cfut-" + secrets.token_urlsafe(24)       # the person's own Cloudflare token (lpc connect cloudflare)
OURS_ACC, OURS_ZONE = "acc-lpd-ours", "zone-techrealm"
USER_ACC, USER_ZONE, USER_DOMAIN = "acc-user-qa", "zone-user-qa", "lpc-e2e.test"


# ------------------------------------------------------------------ fake Cloudflare (both lpd's account and the person's)
class FakeCloudflare:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.tunnels, self.records, self.run_tokens, self.connected, self.calls, self.n = {}, {}, {}, set(), [], 0
            self.fail = {}        # (prefix, method, kind) -> http status

    def secrets(self):
        with self.lock:
            return list(self.run_tokens)

    def live(self, acc):
        with self.lock:
            return {t: v for t, v in self.tunnels.items() if v["account"] == acc}

    def recs(self, zone):
        with self.lock:
            return {r: v for r, v in self.records.items() if v["zone"] == zone}

    @staticmethod
    def kind(p):
        if "/dns_records" in p:
            return "dns"
        if p.endswith("/connections"):
            return "conn"
        if p.endswith("/token"):
            return "token"
        if "/cfd_tunnel" in p:
            return "tunnel"
        return "other"

    def handle(self, prefix, m, path, q, body):
        """(status, json). prefix 'lpd' = lpd's account (mtunnel), 'user' = the person's account (lpc share --domain)."""
        k = self.kind(path)
        with self.lock:
            self.calls.append((prefix, m, path))
            if (prefix, m, k) in self.fail:
                return self.fail[(prefix, m, k)], {"success": False, "errors": [{"code": 10001, "message": "fake outage"}]}
            zones = [{"id": OURS_ZONE, "name": "example.test"}] if prefix == "lpd" else [{"id": USER_ZONE, "name": USER_DOMAIN}]
            acc = OURS_ACC if prefix == "lpd" else USER_ACC
            parts = path.strip("/").split("/")
            ok = lambda r: (200, {"success": True, "result": r})     # noqa: E731
            nf = (404, {"success": False, "errors": [{"code": 1003, "message": "not found"}]})
            if path == "/accounts" and m == "GET":
                return ok([{"id": acc, "name": "QA"}])
            if path == "/zones" and m == "GET":
                return ok([z for z in zones if not q.get("name") or z["name"] == q["name"]])
            if parts[0] == "zones" and len(parts) >= 3 and parts[2] == "dns_records":
                if parts[1] not in [z["id"] for z in zones]:
                    return 403, {"success": False, "errors": [{"code": 10000, "message": "zone not in this token"}]}
                if m == "GET" and len(parts) == 3:
                    return ok([dict(v, id=r) for r, v in self.records.items() if v["zone"] == parts[1] and (not q.get("name") or v["name"] == q["name"])])
                if m == "POST" and len(parts) == 3:
                    if any(v["name"] == body["name"] for v in self.records.values()):
                        return 400, {"success": False, "errors": [{"code": 81053, "message": "record exists"}]}
                    self.n += 1
                    rid = "rec%04d" % self.n
                    self.records[rid] = dict(body, zone=parts[1])
                    return ok({"id": rid})
                if m == "DELETE" and len(parts) == 4:
                    return ok({"id": parts[3]}) if self.records.pop(parts[3], None) else (404, {"success": False, "errors": [{"code": 81044}]})
            if parts[0] == "accounts" and len(parts) >= 3 and parts[2] == "cfd_tunnel":
                if parts[1] != acc:
                    return 403, {"success": False, "errors": [{"code": 10000, "message": "account not in this token"}]}
                if m == "POST" and len(parts) == 3:
                    assert body.get("config_src") == "local", body
                    self.n += 1
                    tid = "00000000-0000-4000-8000-%012d" % self.n
                    self.tunnels[tid] = {"account": acc, "name": body["name"]}
                    return ok({"id": tid, "name": body["name"]})
                tid = parts[3] if len(parts) > 3 else None
                if tid not in self.tunnels:
                    return nf
                if m == "GET" and parts[4:] == ["token"]:
                    tok = "eyJ" + secrets.token_urlsafe(48)        # what a run token looks like: long, base64-ish
                    self.run_tokens[tok] = tid
                    return ok(tok)
                if m == "DELETE" and parts[4:] == ["connections"]:
                    self.connected.discard(tid)
                    return ok(None)
                if m == "DELETE" and len(parts) == 4:
                    self.tunnels.pop(tid)
                    return ok({})
            return 404, {"success": False, "errors": [{"code": 7003, "message": "no route"}]}

    def connect(self, tok):
        with self.lock:
            tid = self.run_tokens.get(tok)
            if tid and tid in self.tunnels:
                self.connected.add(tid)
                return tid
            return None


CF = FakeCloudflare()


class CFHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, d):
        b = json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        body = json.loads(raw) if raw else None
        path, _, qs = self.path.partition("?")
        q = dict(urllib.parse.parse_qsl(qs))
        if path == "/_connect" and self.command == "POST":
            tid = CF.connect((body or {}).get("token", ""))
            return self._send(200 if tid else 404, {"tunnel": tid})
        for prefix, tok in (("lpd", LPD_CF_TOKEN), ("user", USER_CF_TOKEN)):
            if path.startswith("/" + prefix + "/"):
                if self.headers.get("Authorization") != "Bearer " + tok:
                    return self._send(403, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]})
                return self._send(*CF.handle(prefix, self.command, path[len(prefix) + 1:], q, body))
        self._send(404, {"success": False, "errors": [{"code": 7003}]})

    do_GET = do_POST = do_DELETE = _go


_HELD = []


def _closed_port():
    """A port where nothing answers, for this whole run: bound (so no other process can take it, as one could after a close)
    but never listening, so a connect is refused at once."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    _HELD.append(s)
    return s.getsockname()[1]


# ------------------------------------------------------------------ where lpd comes from
def _lpd_source(tmp):
    """A deployd folder with lpdeploy.py + mtunnel.py, or None."""
    d = os.environ.get("LPC_E2E_LPD_DEPLOYD")
    if d:
        return d if os.path.isfile(os.path.join(d, "mtunnel.py")) else None
    d = os.path.join(ROOT, "deployd")
    if os.path.isfile(os.path.join(d, "mtunnel.py")) and os.path.isfile(os.path.join(d, "lpdeploy.py")):
        return d
    git = shutil.which("git")
    if not git:
        return None
    for ref in ("lpc/api", "origin/lpc/api"):
        try:
            r = subprocess.run([git, "-C", ROOT, "archive", "--format=tar", ref, ":(glob)deployd/*.py"], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode or not r.stdout:
            continue
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
            members = [m for m in t.getmembers() if m.isfile() and m.name.startswith("deployd/") and m.name.count("/") == 1
                       and m.name.endswith(".py")]
            for m in members:
                m.name = os.path.basename(m.name)
                t.extract(m, os.path.join(tmp, "deployd"))
        out = os.path.join(tmp, "deployd")
        if os.path.isfile(os.path.join(out, "mtunnel.py")):
            return out
    return None


def _launcher(where, name, script):
    """An executable `name` that runs `script` with this Python: a .cmd on Windows, a sh script elsewhere."""
    if IS_WIN:
        p = os.path.join(where, name + ".cmd")
        with open(p, "w", encoding="utf-8") as f:
            f.write('@echo off\r\n"%s" "%s" %%*\r\n' % (sys.executable, script))
        return p
    p = os.path.join(where, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, script))
    os.chmod(p, 0o755)
    return p


def _alive(pid):
    if IS_WIN:
        r = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True, text=True)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:                                  # a zombie child of ours is gone for this purpose
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")
    except OSError:
        return True


class Run:
    """A running `lpc share ...` with its output gathered on threads (it keeps running until --stop)."""

    def __init__(self, argv, env):
        self.p = subprocess.Popen([sys.executable, "-m", "lp.lpc.main"] + argv, env=env, cwd=env["LP_HOME"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.out, self.err = [], []
        self.ts = [threading.Thread(target=self._pump, args=(self.p.stdout, self.out), daemon=True),
                   threading.Thread(target=self._pump, args=(self.p.stderr, self.err), daemon=True)]
        for t in self.ts:
            t.start()

    @staticmethod
    def _pump(f, acc):
        for line in iter(f.readline, b""):
            acc.append(line.decode("utf-8", "replace"))
        f.close()

    def wait_line(self, timeout=60):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.out:
                return self.out[0]
            if self.p.poll() is not None:
                time.sleep(0.3)
                return self.out[0] if self.out else None
            time.sleep(0.05)
        return None

    def wait_human(self, needle, timeout=60):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if any(needle in x for x in self.out):
                return True
            if self.p.poll() is not None:
                break
            time.sleep(0.05)
        return any(needle in x for x in self.out)

    def finish(self, timeout=40):
        try:
            self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        for t in self.ts:
            t.join(5)
        return self.p.returncode

    @property
    def text(self):
        return "".join(self.out) + "".join(self.err)


class ShareNamedE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lpc-e2e-share-")
        deployd = _lpd_source(cls.tmp)
        if not deployd:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest("the lpd source (lpc/api: deployd/mtunnel.py) is not in this checkout")
        cls.cfs = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CFHandler)
        cls.cfs.daemon_threads = True
        threading.Thread(target=cls.cfs.serve_forever, daemon=True).start()
        cls.cf_base = "http://127.0.0.1:%d" % cls.cfs.server_address[1]
        info = os.path.join(cls.tmp, "lpd.json")
        env = dict(_clean_env(), LPD_SHARE_CF_API=cls.cf_base + "/lpd", LPD_SHARE_CF_TOKEN=LPD_CF_TOKEN,
                   LPD_SHARE_CF_ACCOUNT=OURS_ACC, LPD_SHARE_CF_ZONE=OURS_ZONE, PYTHONDONTWRITEBYTECODE="1")
        cls.lpd_proc = subprocess.Popen([sys.executable, os.path.join(HERE, "lpd_share_harness.py"), deployd, info], env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        t0 = time.time()
        while not os.path.isfile(info):
            if cls.lpd_proc.poll() is not None:
                err = cls.lpd_proc.stderr.read().decode("utf-8", "replace")
                cls.cfs.shutdown()
                shutil.rmtree(cls.tmp, ignore_errors=True)
                if cls.lpd_proc.returncode == 3:
                    raise unittest.SkipTest(err.strip())
                raise RuntimeError("lpd did not start: " + err[-2000:])
            if time.time() - t0 > 60:
                cls.lpd_proc.kill()
                raise RuntimeError("lpd did not start within 60 s")
            time.sleep(0.05)
        with open(info, encoding="utf-8") as f:
            d = json.load(f)
        cls.lpd_base, cls.lp_key = "http://127.0.0.1:%d" % d["port"], d["token"]
        cls.bin = os.path.join(cls.tmp, "bin")
        os.makedirs(cls.bin)
        cls.cf_bin = _launcher(cls.bin, "cloudflared", os.path.join(FAKES, "fake_cloudflared.py"))
        cls.lpws_bin = os.environ.get("LPC_E2E_LPWS") or _launcher(cls.bin, "lpws", os.path.join(FAKES, "fake_lpws.py"))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.lpd_proc.stdin.close()
            cls.lpd_proc.wait(timeout=15)
        except Exception:
            cls.lpd_proc.kill()
        cls.lpd_proc.stderr.close()
        cls.cfs.shutdown()
        cls.cfs.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        CF.reset()
        self.home = tempfile.mkdtemp(prefix="home-", dir=self.tmp)
        self.dir = tempfile.mkdtemp(prefix="myapp-", dir=self.tmp)
        self.cfd = os.path.join(self.home, "cloudflared-calls")
        os.makedirs(self.cfd)
        self.runs = []
        self._lpd_clear()

    def tearDown(self):
        for r in self.runs:                      # a test that failed half-way: end what it started
            if r.p.poll() is None:
                subprocess.run([sys.executable, "-m", "lp.lpc.main", "share", self.dir, "--stop"], env=self.env(), capture_output=True, timeout=60)
                r.finish(20)
        for f in sorted(os.listdir(self.cfd)):
            try:
                with open(os.path.join(self.cfd, f), encoding="utf-8") as fh:
                    pid = int(f.split(".")[0])
                    json.load(fh)
                if _alive(pid):
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True) if IS_WIN else os.kill(pid, 9)
            except (OSError, ValueError):
                pass

    # -------------------------------------------------------------- helpers
    def env(self, **over):
        e = dict(_clean_env(), LP_HOME=self.home, HOME=self.home, USERPROFILE=self.home, PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1",
                 LPC_LPWS=self.lpws_bin, LPC_CLOUDFLARED=self.cf_bin, LPC_API_BASE=self.lpd_base, LOGICPACKS_API_KEY=self.lp_key,
                 LPC_CF_API=self.cf_base + "/user", CLOUDFLARE_API_TOKEN=USER_CF_TOKEN, FAKE_CF_CONTROL=self.cf_base,
                 FAKE_CLOUDFLARED_DIR=self.cfd, LPC_NO_BROWSER="1", LPC_NO_INPUT="1")
        for k, v in over.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return e

    def share(self, *args, **env):
        r = Run(["share", self.dir] + list(args), self.env(**env))
        self.runs.append(r)
        return r

    def stop(self, run, **env):
        s = subprocess.Popen([sys.executable, "-m", "lp.lpc.main", "share", self.dir, "--stop", "--json"], env=self.env(**env),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        t0 = time.time()
        while s.poll() is None and time.time() - t0 < 90:
            run.p.poll()          # reap the share process as soon as it ends (its parent is this test, not a shell)
            time.sleep(0.05)
        took = time.time() - t0
        so, se = s.communicate(timeout=30)
        self.assertEqual(s.returncode, 0, se.decode("utf-8", "replace"))
        self.assertEqual(json.loads(so.decode()), {"ok": True, "stopped": True, "command": "share"})
        # "--stop is quick": 10 s on an idle machine (the share's own loop looks every 2 s: ~2.5 s here), plus twice what the
        # same command with nothing to stop takes right now on this machine, at most 6 s more: a fixed 10 s failed on a
        # loaded runner, and the cap keeps the guard tight (never past 16 s) when the no-op itself is slow.
        # The bug it guards (5 s waits on a reaped child, 5 retries of a removed Cloudflare object) adds 5-15 s.
        idle = tempfile.mkdtemp(prefix="nothing-shared-", dir=self.tmp)
        t1 = time.time()
        n = subprocess.run([sys.executable, "-m", "lp.lpc.main", "share", idle, "--stop", "--json"], env=self.env(**env),
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        noop = time.time() - t1
        self.assertEqual((n.returncode, json.loads(n.stdout)["stopped"]), (0, False), n.stderr)
        limit = 10 + min(2 * noop, 6)
        self.assertLess(took, limit, "--stop is quick: %.1f s (limit %.1f s), the same command with nothing to stop %.1f s"
                        % (took, limit, noop))
        code = run.finish(40)
        self.assertEqual(code, 0, run.text)
        self.assertFalse(_alive(self._cloudflared_pid()), "cloudflared ended with the share")
        return so.decode() + se.decode()

    def lpd(self, method, path, body=None):
        req = urllib.request.Request(self.lpd_base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.lp_key, "Content-Type": "application/json"})
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with op.open(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _lpd_clear(self):
        st, d = self.lpd("GET", "/v1/share/tunnels")
        assert st == 200, d
        for t in d["tunnels"]:
            self.lpd("DELETE", "/v1/share/tunnels/" + t["id"])

    def _cloudflared(self):
        rows = []
        for f in sorted(os.listdir(self.cfd)):
            with open(os.path.join(self.cfd, f), encoding="utf-8") as fh:
                rows.append(dict(json.load(fh), pid=int(f.split(".")[0])))
        return rows

    def _cloudflared_pid(self):
        rows = self._cloudflared()
        return rows[-1]["pid"] if rows else -1

    def one_json(self, run):
        line = run.wait_line(60)
        self.assertIsNotNone(line, "no JSON from lpc share: " + run.text[-3000:])
        return json.loads(line)

    def assert_no_secrets(self, *texts):
        words = [self.lp_key, LPD_CF_TOKEN, USER_CF_TOKEN] + CF.secrets()
        blob = "\n".join(texts)
        for root, _dirs, files in os.walk(self.home):      # lpc's own files: state, logs, cloudflared's log
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    blob += "\n" + fh.read().decode("utf-8", "replace")
        for w in words:
            self.assertNotIn(w, blob)
            self.assertNotIn(w[:14], blob, "a piece of a token")

    # -------------------------------------------------------------- 1. a named tunnel on our domain, through lpd's mtunnel
    def test_named_tunnel_through_lpd_mtunnel_and_stop(self):
        r = self.share("--json")
        d = self.one_json(r)
        self.assertEqual((d["ok"], d["mode"], d["note"], d["why"]), (True, "named", None, None), d)
        self.assertEqual(d["command"], "share")
        self.assertEqual(d["folder"], os.path.realpath(self.dir))
        host = d["url"][len("https://"):]
        self.assertTrue(d["url"].startswith("https://") and host.endswith("-lpc.example.test"), d["url"])
        self.assertTrue(host.startswith("myapp-"), "the label is the folder name")
        self.assertEqual(sorted(d["links"]), ["developer", "viewer"])
        for link in d["links"].values():
            self.assertTrue(link.startswith(d["url"] + "/#t="), link)
        # lpd has it, live, for this account; never the run token in a listing
        st, lst = self.lpd("GET", "/v1/share/tunnels")
        self.assertEqual(st, 200)
        self.assertEqual([t["hostname"] for t in lst["tunnels"]], [host])
        self.assertNotIn("token", json.dumps(lst))
        tid_lpd = lst["tunnels"][0]["id"]
        # Cloudflare (lpd's account): one tunnel, a proxied CNAME to it, the connector presented the minted token
        tunnels, recs = CF.live(OURS_ACC), CF.recs(OURS_ZONE)
        self.assertEqual(len(tunnels), 1)
        cft = list(tunnels)[0]
        self.assertEqual([(v["type"], v["name"], v["content"], v["proxied"]) for v in recs.values()],
                         [("CNAME", host, cft + ".cfargotunnel.com", True)])
        self.assertEqual(CF.connected, {cft})
        self.assertEqual(CF.live(USER_ACC), {}, "nothing in the person's own account")
        runs = self._cloudflared()
        self.assertEqual(len(runs), 1)
        c = runs[0]
        self.assertTrue(c["named"])
        self.assertEqual(c["token_sha256"], hashlib.sha256(CF.secrets()[0].encode()).hexdigest())
        self.assertEqual(c["argv"][0], "tunnel")
        self.assertIn("run", c["argv"])
        for s in CF.secrets() + [self.lp_key]:
            self.assertNotIn(s, " ".join(c["argv"]), "secrets go in the environment, never on the command line")
        self.assertTrue(c["url"].startswith("http://127.0.0.1:"), c["url"])
        with open(os.path.join(self.home, "share", "cloudflared.log"), encoding="utf-8") as f:
            log = f.read()
        self.assertIn("origin answered 200", log, "cloudflared reached lpws's share port with the secret Host")
        # more people while it runs: another one-time link on the same address
        inv = subprocess.run([sys.executable, "-m", "lp.lpc.main", "share", self.dir, "--invite", "viewer", "--json"], env=self.env(),
                             capture_output=True, timeout=60)
        self.assertEqual(inv.returncode, 0, inv.stderr)
        self.assertTrue(json.loads(inv.stdout)["links"]["viewer"].startswith(d["url"] + "/#t="))
        out = self.stop(r)
        self.assertEqual(len([x for x in r.out if x.strip()]), 1, "--json: exactly one object on stdout: %r" % r.out)
        st, lst = self.lpd("GET", "/v1/share/tunnels")
        self.assertEqual(lst["tunnels"], [])
        self.assertEqual(self.lpd("GET", "/v1/share/tunnels/" + tid_lpd)[1]["state"], "deleted")
        self.assertEqual((CF.live(OURS_ACC), CF.recs(OURS_ZONE)), ({}, {}), "tunnel and DNS record gone at Cloudflare")
        self.assertFalse(os.listdir(os.path.join(self.home, "share")) and
                         [f for f in os.listdir(os.path.join(self.home, "share")) if f.endswith(".json")], "no share state left")
        self.assert_no_secrets(r.text, out, inv.stdout.decode(), inv.stderr.decode())

    def test_human_output_names_the_link(self):
        r = self.share()
        self.assertTrue(r.wait_human("Sharing "), r.text)
        self.assertTrue(r.wait_human("developer"), r.text)
        txt = "".join(r.out)
        self.assertRegex(txt, r"Sharing .* at https://myapp-[a-z0-9-]+-lpc\.example\.test")
        self.assertNotIn("temporary", txt)
        out = self.stop(r)
        self.assert_no_secrets(r.text, out)

    # -------------------------------------------------------------- 2. --domain in the person's own Cloudflare
    def test_domain_in_their_own_cloudflare(self):
        dom = "app." + USER_DOMAIN
        r = self.share("--domain", dom, "--json")
        d = self.one_json(r)
        self.assertEqual((d["ok"], d["mode"], d["url"], d["note"]), (True, "domain", "https://" + dom, None), d)
        tunnels, recs = CF.live(USER_ACC), CF.recs(USER_ZONE)
        self.assertEqual(len(tunnels), 1)
        cft = list(tunnels)[0]
        self.assertEqual([(v["type"], v["name"], v["content"], v["proxied"]) for v in recs.values()],
                         [("CNAME", dom, cft + ".cfargotunnel.com", True)])
        self.assertEqual(CF.connected, {cft})
        self.assertEqual((CF.live(OURS_ACC), self.lpd("GET", "/v1/share/tunnels")[1]["tunnels"]), ({}, []), "lpd not asked")
        self.assertFalse([c for c in CF.calls if c[0] == "lpd"])
        out = self.stop(r)
        self.assertEqual((CF.live(USER_ACC), CF.recs(USER_ZONE)), ({}, {}), "their tunnel and DNS record removed on stop")
        self.assert_no_secrets(r.text, out)

    def test_domain_name_taken_is_a_conflict(self):
        dom = "taken." + USER_DOMAIN
        CF.records["pre"] = {"zone": USER_ZONE, "type": "A", "name": dom, "content": "192.0.2.1"}
        r = self.share("--domain", dom, "--json")
        d = self.one_json(r)
        code = r.finish()
        self.assertEqual((code, d["ok"], d["error"]["code"], d["exit_code"]), (8, False, "conflict", 8), d)
        self.assertIn("already has a DNS record", d["error"]["message"])
        self.assertEqual(CF.live(USER_ACC), {}, "no tunnel made")
        self.assert_no_secrets(r.text)
        self._no_lpws_left()

    def test_domain_cloudflare_unreachable_is_a_plain_network_error(self):
        r = self.share("--domain", "app." + USER_DOMAIN, "--json", LPC_CF_API="http://127.0.0.1:%d/user" % _closed_port())
        d = self.one_json(r)
        code = r.finish()
        self.assertEqual((code, d["ok"], d["error"]["code"]), (12, False, "network"), d)
        self.assertIn("cannot reach", d["error"]["message"])
        self.assertNotIn("Traceback", r.text)
        self.assert_no_secrets(r.text)
        self._no_lpws_left()

    def test_domain_cloudflare_refuses_the_token(self):
        r = self.share("--domain", "app." + USER_DOMAIN, CLOUDFLARE_API_TOKEN="cfut-wrong-" + secrets.token_hex(12))
        code = r.finish()
        self.assertNotEqual(code, 0)
        self.assertIn("Cloudflare", "".join(r.err))
        self.assertNotIn("Traceback", r.text)
        self.assert_no_secrets(r.text)

    # -------------------------------------------------------------- 3. degrading
    def test_api_down_gives_a_temporary_link_and_says_so(self):
        r = self.share("--json", LPC_API_BASE="http://127.0.0.1:%d" % _closed_port())
        d = self.one_json(r)
        self.assertEqual((d["ok"], d["mode"]), (True, "quick"), d)
        self.assertRegex(d["url"], r"^https://fake-e2e-[0-9a-f]+\.trycloudflare\.com$")
        self.assertIn("temporary link", d["note"])
        self.assertTrue(d["why"] and ("not answering" in d["why"] or "did not answer" in d["why"]), d)
        self.assertEqual(CF.live(OURS_ACC), {})
        c = self._cloudflared()[0]
        self.assertFalse(c["named"])
        out = self.stop(r)
        self.assert_no_secrets(r.text, out)

    def test_api_down_human_text_is_plain(self):
        r = self.share(LPC_API_BASE="http://127.0.0.1:%d" % _closed_port())
        self.assertTrue(r.wait_human("Sharing "), r.text)
        txt = "".join(r.out)
        self.assertIn("temporary link (trycloudflare), our own links come back when LogicPacks API is online", txt)
        self.stop(r)

    def test_lpd_up_but_its_cloudflare_down_says_lpds_reason(self):
        CF.fail[("lpd", "POST", "tunnel")] = 503
        r = self.share("--json")
        d = self.one_json(r)
        self.assertEqual(d["mode"], "quick", d)
        self.assertIn("can't be made right now", d["why"] or "", d)
        self.assertEqual(self.lpd("GET", "/v1/share/tunnels")[1]["tunnels"], [])
        out = self.stop(r)
        self.assert_no_secrets(r.text, out)

    def test_not_signed_in_gives_a_temporary_link(self):
        r = self.share("--json", LOGICPACKS_API_KEY=None)
        d = self.one_json(r)
        self.assertEqual(d["mode"], "quick", d)
        self.assertIn("Not signed in", d["why"] or "")
        self.assertFalse([c for c in CF.calls if c[0] == "lpd"], "lpd not asked without a sign-in")
        self.stop(r, LOGICPACKS_API_KEY=None)

    def test_cloudflared_cannot_connect_exits_nonzero_and_cleans_up(self):
        r = self.share("--json", FAKE_CLOUDFLARED_FAIL="1")
        d = self.one_json(r)
        code = r.finish()
        self.assertNotEqual(code, 0)
        self.assertEqual((d["ok"], d["exit_code"]), (False, code), d)
        self.assertIn("cloudflared exited", d["error"]["message"])
        self.assertEqual(self.lpd("GET", "/v1/share/tunnels")[1]["tunnels"], [], "the minted tunnel went back to lpd")
        self.assertEqual((CF.live(OURS_ACC), CF.recs(OURS_ZONE)), ({}, {}))
        self.assert_no_secrets(r.text)
        self._no_lpws_left()

    def test_stop_when_nothing_is_shared(self):
        s = subprocess.run([sys.executable, "-m", "lp.lpc.main", "share", self.dir, "--stop", "--json"], env=self.env(),
                           capture_output=True, timeout=60)
        self.assertEqual((s.returncode, json.loads(s.stdout)), (0, {"ok": True, "stopped": False, "command": "share"}))
        p = subprocess.run([sys.executable, "-m", "lp.lpc.main", "share", self.dir, "--people", "--json"], env=self.env(),
                           capture_output=True, timeout=60)
        j = json.loads(p.stdout)
        self.assertEqual((p.returncode, j["ok"], j["error"]["code"]), (6, False, "not_found"), j)

    def _no_lpws_left(self):
        """A failed share stops the lpws it started (LPC_LPWS: one only for this share)."""
        ws = os.path.join(self.home, "ws")
        for root, _d, files in os.walk(ws):
            self.assertNotIn("lpc-share-server.json", files, "the share's lpws record is gone")
            if "fake-lpws.pid" in files:
                with open(os.path.join(root, "fake-lpws.pid")) as f:
                    pid = int(f.read().strip() or 0)
                t0 = time.time()
                while _alive(pid) and time.time() - t0 < 30:     # a poll: at once on an idle machine, slower under load
                    time.sleep(0.1)
                self.assertFalse(_alive(pid), "the share's lpws was stopped")


def _clean_env():
    """This process's env without proxies (everything here is on 127.0.0.1) or a real sign-in / Cloudflare token of the Mac."""
    drop = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "LOGICPACKS_API_KEY",
            "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "LPC_API_OFF", "LPC_SHARE_NO_API", "LPC_JSON", "LP_REGISTRY",
            "LPC_PREFER", "TUNNEL_TOKEN")
    e = {k: v for k, v in os.environ.items() if k not in drop}
    e["NO_PROXY"] = e["no_proxy"] = "127.0.0.1,localhost"
    return e


if __name__ == "__main__":
    unittest.main()
