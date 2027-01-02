"""Contract: `lpc gpu` on LogicPacks credits (the pool provider) against M12's REAL lpd handlers, in-process.

What is real here:
  * lpc: the real `lpc` router in a child process (python -m lp.lpc.main ...): lp/lpc/account.py, lp/gpurent (PoolRental), lp/gpu.send_launch.
  * lpd: M12's deployd tree (branch lpc/api: lpdeploy.API, gpu.route, mkeys._auth, mlpc.account), served over HTTP from this process on a
    throwaway database (LPD_DATA in a temp dir).
What is a stand-in (no money, no network, no real box):
  * the gateway's key check (mkeys.ask): says yes only to the one QA key, and records the reservations lpd asks for;
  * Vast.ai: a local fake (offers, rent, instances, destroy); the "box" reports its own check to lpd like a real one does;
  * ssh: LPC_SSH points at a tiny script that answers `true` and echoes commands (there is no machine behind the fake provider);
  * the api.logicpacks.io front: /v1/health answered the way the registry answers it, everything else passed to lpd unchanged
    (lpd itself has no /v1/health: see test_02);
  * users.registry_handle: on the node the launcher side adds that column to the shared lpd.db (mguest.py); added here the same way.

Where lpd comes from: LPC_LPD_SRC (a folder holding deployd/ or lpdeploy.py), else `git archive <ref> deployd` of this repo with ref =
LPC_LPD_REF, lpc/api, or origin/lpc/api. Without any of them the module is skipped and says why.
Run: python3 -m unittest tests.test_lpc_gpu_credits_contract -v
"""
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNT = "lpqa_gpucontract"                           # a QA handle; never a real person's account
KEY = "lpk_qagpucontract001_" + "Q" * 43             # shaped like a managed key (mkeys.KEY_RE); fake, only this test knows it gitleaks:allow
KEY_ID = "qagpucontract001"
VAST_KEY = "test-vast-key-contract"
BOX_IP, BOX_PORT = "203.0.113.9", 40022

FAKE_SSH = r'''
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[-1]
if "-t" in sys.argv[1:3]:
    sys.exit(0)
if cmd == "true":
    sys.exit(0)
print("ran:" + cmd)
'''

S = {}            # module state: lpd module, servers, temp dirs


# ------------------------------------------------------------------ lpd source
def _git(*a):
    return subprocess.run(["git", "-C", ROOT] + list(a), capture_output=True, text=True, timeout=60)


def _lpd_tree():
    """(folder with lpdeploy.py, where it came from) or (None, why)."""
    src = os.environ.get("LPC_LPD_SRC")
    if src:
        for d in (os.path.join(src, "deployd"), src):
            if os.path.isfile(os.path.join(d, "lpdeploy.py")) and os.path.isfile(os.path.join(d, "mlpc.py")):
                return d, "LPC_LPD_SRC " + d
        return None, "LPC_LPD_SRC=%s holds no deployd with lpdeploy.py and mlpc.py" % src
    if not shutil.which("git"):
        return None, "no git to read M12's deployd from"
    refs = [r for r in (os.environ.get("LPC_LPD_REF"), "lpc/api", "origin/lpc/api") if r]
    for ref in refs:
        r = _git("rev-parse", "--verify", "-q", ref + "^{commit}")
        if r.returncode != 0:
            continue
        sha = r.stdout.strip()
        if _git("cat-file", "-e", sha + ":deployd/mlpc.py").returncode != 0:
            continue
        out = tempfile.mkdtemp(prefix="lpc-lpd-src-")
        tar = os.path.join(out, "deployd.tar")
        r = subprocess.run(["git", "-C", ROOT, "archive", "-o", tar, sha, "deployd"], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            shutil.rmtree(out, ignore_errors=True)
            continue
        with tarfile.open(tar) as t:
            t.extractall(out, filter="data") if hasattr(tarfile, "data_filter") else t.extractall(out)
        os.remove(tar)
        S["src_tmp"] = out
        return os.path.join(out, "deployd"), "%s %s" % (ref, sha[:8])
    return None, "M12's lpd (deployd/mlpc.py) is not in this checkout: none of %s (set LPC_LPD_SRC or LPC_LPD_REF)" % ", ".join(refs)


# ------------------------------------------------------------------ fakes
class FakeVast:
    def __init__(self):
        self.instances, self.calls, self.next_id = {}, [], 9100
        self.offers = {"RTX 4090": [{"id": 21, "dph_total": 0.35, "gpu_name": "RTX 4090", "gpu_ram": 24564, "geolocation": "Lyon, FR"},
                                    {"id": 23, "dph_total": 0.41, "gpu_name": "RTX 4090", "gpu_ram": 24564, "geolocation": "Turku, FI"}],
                       "RTX 3090": [{"id": 11, "dph_total": 0.30, "gpu_name": "RTX 3090", "gpu_ram": 24576, "geolocation": "Oslo, NO"}]}

    def handler(fake):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _j(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _do(self):
                u = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                auth = self.headers.get("Authorization")
                fake.calls.append((self.command, u.path, auth, body))
                p = u.path.rstrip("/")
                if p == "/api/v0/bundles":
                    q = json.loads(urllib.parse.parse_qs(u.query)["q"][0])
                    g, mx = q.get("gpu_name", {}).get("eq"), q.get("dph_total", {}).get("lte", 99)
                    return self._j(200, {"offers": [o for o in fake.offers.get(g, []) if o["dph_total"] <= mx]})
                if auth != "Bearer " + VAST_KEY:
                    return self._j(401, {"error": "auth"})
                if p == "/api/v0/users/current":
                    return self._j(200, {"credit": 50.0})
                if p == "/api/v0/instances" and self.command == "GET":
                    return self._j(200, {"instances": list(fake.instances.values())})
                m = re.match(r"^/api/v0/asks/(\d+)$", p)
                if m and self.command == "PUT":
                    fake.next_id += 1
                    iid = fake.next_id
                    fake.instances[iid] = {"id": iid, "label": body["label"], "actual_status": "running", "dph_total": 0.35,
                                           "public_ipaddr": BOX_IP, "ports": {"22/tcp": [{"HostPort": str(BOX_PORT)}]},
                                           "start_date": time.time(), "image": body["image"], "onstart": body["onstart"]}
                    lid, tok = body["label"][len("lpgrant-"):], body["onstart"].split("umask 077; echo ")[1].split(" ")[0]
                    threading.Thread(target=_box_reports, args=(lid, tok), daemon=True).start()     # the box checks itself
                    return self._j(200, {"success": True, "new_contract": iid})
                m = re.match(r"^/api/v0/instances/(\d+)(/ssh)?$", p)
                if m:
                    iid = int(m.group(1))
                    if m.group(2):
                        fake.instances.get(iid, {})["ssh_key"] = body.get("ssh_key")
                        return self._j(200, {"success": True})
                    if self.command == "DELETE":
                        fake.instances.pop(iid, None)
                        return self._j(200, {"success": True})
                    return self._j(200, {"instances": fake.instances.get(iid)})
                return self._j(404, {"error": "no route"})
            do_GET = do_PUT = do_POST = do_DELETE = _do
        return H


def _box_reports(lid, tok):
    _lpd_call("POST", "/v1/gpu/boot/" + lid, {"token": tok, "gpu": "24564,1,580.1", "hf": "90000000", "cdn": "60000000", "disk_ms": 300, "ssh": 1})


class Gateway:
    """the gateway's side of a managed key, as lpd's mkeys.ask sees it, and /v1/check for mlpc.account"""

    def __init__(self):
        self.asked, self.yes = [], True

    def ask(self, act, body):
        self.asked.append((act, dict(body)))
        if act != "check":
            return (0, {}) if act == "changed" else (200, {"ok": True})     # no watcher vouching: every call asks (mkeys' safe mode)
        if not self.yes or body.get("id") != KEY_ID or body.get("sha256") != hashlib.sha256(KEY.encode()).hexdigest():
            return 401, {"error": {"code": "invalid_token", "message": "That key is switched off."}}
        return 200, {"ok": True, "account": ACCOUNT, "machine": None}


class FrontH(http.server.BaseHTTPRequestHandler):
    """api.logicpacks.io as lpc sees it after the move: /v1/health is the registry's, the rest is lpd."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else None
        S["front_seen"].append((self.command, self.path, self.headers.get("Authorization")))
        if self.path.split("?")[0] == "/v1/health":
            return self._send(200, b'{"ok": true, "service": "registry"}', "application/json")
        if self.path.split("?")[0] == "/ai/v1/check":
            return self._send(200, json.dumps(GW_CHECK).encode(), "application/json")
        hdr = {k: v for k, v in self.headers.items() if k.lower() in ("authorization", "content-type", "accept", "user-agent", "x-lp-client")}
        hdr["Host"] = "deploy.logicpacks.io"
        c = http.client.HTTPConnection("127.0.0.1", S["lpd_port"], timeout=60)
        try:
            c.request(self.command, self.path, body=raw, headers=hdr)
            r = c.getresponse()
            b = r.read()
            self._send(r.status, b, r.getheader("Content-Type") or "application/json")
        finally:
            c.close()

    def _send(self, code, b, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    do_GET = do_POST = do_DELETE = _go


GW_CHECK = {"ok": True, "valid": True, "account": ACCOUNT, "plan": "access", "balance_usd": 1.5, "payg": {"left_usd": 0.5},
            "buckets": {"creative": {"left_credits": 100}}}


class GwH(FrontH):
    def _go(self):
        if self.path == "/v1/check" and self.headers.get("Authorization") == "Bearer " + KEY:
            return self._send(200, json.dumps(GW_CHECK).encode(), "application/json")
        return self._send(401, b'{"error": {"code": "invalid_token"}}', "application/json")

    do_GET = do_POST = _go


def _serve(handler):
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    S.setdefault("servers", []).append(s)
    return s


def _lpd_call(m, path, body=None, tok=None):
    c = http.client.HTTPConnection("127.0.0.1", S["lpd_port"], timeout=30)
    h = {"Host": "deploy.logicpacks.io"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        h["Content-Type"] = "application/json"
    try:
        c.request(m, path, body=data, headers=h)
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")
    finally:
        c.close()


# ------------------------------------------------------------------ module setup: lpd + fakes in this process
def setUpModule():
    tree, where = _lpd_tree()
    if not tree:
        raise unittest.SkipTest(where)
    S["where"] = where
    S["tmp"] = tempfile.mkdtemp(prefix="lpc-gpu-contract-")
    S["front_seen"] = []
    fv = FakeVast()
    vs = _serve(FakeVast.handler(fv))
    gs = _serve(GwH)
    S["vast"], S["gw"] = fv, Gateway()
    S["env0"] = {k: os.environ.get(k) for k in ("LPD_DATA", "LPD_GPU_VAST_BASE", "LPD_GPU_VAST_KEY", "LPD_GPU_ALLOWED", "LPD_GATEWAY_URL",
                                                  "LPD_APP_DOMAIN", "LPM_NEW_SIGNUP_HOLD_FROM")}
    os.environ.update({"LPD_DATA": os.path.join(S["tmp"], "lpd"), "LPD_GPU_VAST_BASE": "http://127.0.0.1:%d/api/v0" % vs.server_address[1],
                       "LPD_GPU_VAST_KEY": VAST_KEY, "LPD_GPU_ALLOWED": "RTX 3090,RTX 4090",
                       "LPD_GATEWAY_URL": "http://127.0.0.1:%d" % gs.server_address[1], "LPD_APP_DOMAIN": "example.test"})
    os.makedirs(os.environ["LPD_DATA"])
    os.environ.pop("LPM_NEW_SIGNUP_HOLD_FROM", None)
    sys.path.insert(0, tree)
    S["path"] = tree
    import lpdeploy as L
    L.init_db()
    with L.DB_LOCK, L.db() as c:          # on the node the launcher side adds it to the shared lpd.db (mguest.py); the deploy service alone does not
        if "registry_handle" not in {x[1] for x in c.execute("pragma table_info(users)")}:
            c.execute("alter table users add column registry_handle text")
    L.log = lambda *a: S.setdefault("logs", []).append(" ".join(str(x) for x in a))
    import gpu
    import mkeys
    import mlpc  # noqa: F401  (M12: GET /v1/lpc/account, /v1/lpc/probe)
    gpu.bind(L)
    mkeys.bind(L)
    gpu._login = lambda host, port, key: "ok"          # no machine behind the fake provider
    gpu.PRICE_MODELS = ["RTX 3090", "RTX 4090"]
    S["mkeys_ask"] = mkeys.ask
    mkeys.ask = S["gw"].ask
    S["L"], S["gpu"], S["mkeys"] = L, gpu, mkeys
    api = _serve(L.API)
    S["lpd_port"] = api.server_address[1]
    gpu.fetch_prices()                                  # what lpd's price thread does every LPD_GPU_PRICES_SECS
    front = _serve(FrontH)
    S["front"] = "http://127.0.0.1:%d" % front.server_address[1]
    # a closed port for "the API does not answer"
    s = __import__("socket").socket()
    s.bind(("127.0.0.1", 0))
    S["dead"] = "http://127.0.0.1:%d" % s.getsockname()[1]
    s.close()
    home = os.path.join(S["tmp"], "lphome")
    user = os.path.join(S["tmp"], "user")
    os.makedirs(home)
    os.makedirs(user)
    fs = os.path.join(S["tmp"], "fake_ssh.py")
    with open(fs, "w") as f:
        f.write(FAKE_SSH)
    S["sshlog"] = os.path.join(S["tmp"], "ssh.log")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LPD_", "LPC_", "LP_", "VAST_", "LOGICPACKS_")) and
           k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env.update(HOME=user, USERPROFILE=user, LP_HOME=home, LP_MASTER_BACKEND="file", LPC_API_BASE=S["front"], LOGICPACKS_API_KEY=KEY,
               LPC_SSH=json.dumps([sys.executable, fs]), FAKE_SSH_LOG=S["sshlog"], LPC_GPU_POLL_S="0.3", LPC_NO_BROWSER="1",
               LP_MACHINE_NO_REAP="1", PYTHONPATH=ROOT, PYTHONUNBUFFERED="1", NO_PROXY="127.0.0.1,localhost", LPD_API=S["dead"])
    S["env"], S["home"] = env, home


def tearDownModule():
    if "L" in S:
        S["mkeys"].ask = S["mkeys_ask"]
    for s in S.get("servers", []):
        s.shutdown()
        s.server_close()
    if S.get("path") in sys.path:
        sys.path.remove(S["path"])
    if S.get("path"):            # M12's lpdeploy, gpu, mkeys ... must not stand in for this tree's deployd in later tests of the same run
        top = os.path.realpath(S["path"]) + os.sep
        for name, mod in list(sys.modules.items()):
            f = getattr(mod, "__file__", None) or ""
            if f and os.path.realpath(f).startswith(top):
                sys.modules.pop(name, None)
    for k, v in (S.get("env0") or {}).items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    for d in (S.get("tmp"), S.get("src_tmp")):
        if d and os.path.isdir(d) and os.path.basename(d).startswith(("lpc-gpu-contract-", "lpc-lpd-src-")):
            shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ helpers
def _work():
    """lpc gpu --json writes its note (GPU-ACCESS.md, .lpc/gpu.json) in the folder it runs in: a throwaway one, never the checkout"""
    d = os.path.join(S["tmp"], "work")
    os.makedirs(d, exist_ok=True)
    return d


def lpc(*args, env=None, timeout=240):
    """the real lpc router in a child process: (exit code, the one JSON object on stdout or None, stdout, stderr)"""
    r = subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), env=dict(S["env"], **(env or {})), cwd=_work(),
                       capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    S.setdefault("outputs", []).append(r.stdout + r.stderr)
    obj = None
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    if lines:
        try:
            obj = json.loads(r.stdout)
        except ValueError:
            obj = None
    return r.returncode, obj, r.stdout, r.stderr


def rows(sql, *a):
    L = S["L"]
    with L.DB_LOCK, L.db() as c:
        return [dict(x) for x in c.execute(sql, a)]


def uid():
    r = rows("select id from users where registry_handle=?", ACCOUNT)
    return r[0]["id"] if r else None


def set_gpu_credits(n):
    L, gpu = S["L"], S["gpu"]
    have = gpu.balance(uid())
    if n != have:
        L.credit_add(uid(), "gpu", n - have, "adjust", ref="contract-test", by="test")
    return gpu.balance(uid())


def fresh_account(n):
    """lpd's balance = n GPU credits, and lpc's cached account says so too (lpc whoami, as after lpc login)"""
    set_gpu_credits(n)
    code, d, out, err = lpc("whoami", "--json")
    assert code == 0 and d["credits"]["gpu_credits"] == float(n), (out, err)


def reset_limits():
    S["L"].BUCKETS.clear()
    S["gw"].yes = True


# ------------------------------------------------------------------ the contract
class Contract(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        reset_limits()

    def assertOneJson(self, out, obj):
        self.assertIsNotNone(obj, "stdout must be exactly one JSON object, got: %r" % out[:400])
        self.assertEqual(len([x for x in out.splitlines() if x.strip()]) >= 1, True)

    def test_01_lpd_is_m12s(self):
        """the handlers under test are M12's: /v1/lpc/probe (mlpc) answers through the front, /v1/gpu/prices is public"""
        code, d = _lpd_call("GET", "/v1/lpc/probe")
        self.assertEqual((code, d["ok"], d["api"]), (200, True, "lpd"), S["where"])
        code, d = _lpd_call("GET", "/v1/gpu/prices")
        self.assertEqual(code, 200)
        self.assertTrue(any(r["gpu"] == "RTX 4090" and r.get("lowest_credits_h") == 35.0 for r in d["models"]), d)
        self.assertFalse(any("usd" in k for r in d["models"] for k in r), "lpd's public prices are in credits only")

    def test_02_lpd_alone_has_no_health_the_front_must_route_it(self):
        """lpc's API probe is GET <api>/v1/health (lp/lpc/api.py). lpd does not serve it (no 200), so LPC_API_BASE must be the front that
        sends /v1/health to the registry and /v1/gpu, /v1/lpc, /v1/share to lpd (M12-API-MOVE-PLAN: api.logicpacks.io)."""
        self.assertNotEqual(_lpd_call("GET", "/v1/health")[0], 200, "lpd has no health route (it answers 401/404)")
        c = http.client.HTTPConnection("127.0.0.1", int(S["front"].rsplit(":", 1)[1]), timeout=10)
        c.request("GET", "/v1/health")
        self.assertEqual(c.getresponse().status, 200)
        c.close()

    def test_03_whoami_pulls_gpu_credits_from_lpds_books(self):
        code, d, out, err = lpc("whoami", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertOneJson(out, d)
        self.assertTrue(d["signed_in"])
        self.assertEqual(d["handle"], ACCOUNT, "the account comes from lpd's GET /v1/lpc/account (provisioned from the key)")
        self.assertIsNotNone(uid(), "lpd made the launcher account for the key (mkeys.provision)")
        self.assertEqual(set(d["credits"]), {"ai_usd", "studio_usd", "gpu_credits", "compute_credits"})
        set_gpu_credits(200)
        code, d, out, err = lpc("whoami", "--json")
        self.assertEqual((code, d["credits"]["gpu_credits"]), (0, 200.0), "GPU credits are lpd's pool 'gpu' balance")
        self.assertEqual(d["credits"]["ai_usd"], 1.5, "AI credits: the gateway's /v1/check through lpd")
        self.assertIn(("GET", "/v1/lpc/account", "Bearer " + KEY), S["front_seen"])
        checks = [b for a, b in S["gw"].asked if a == "check"]
        self.assertTrue(checks and all(b["spend"] is False for b in checks), "reading the account never spends")

    def test_04_prices_on_the_pool(self):
        code, d, out, err = lpc("gpu", "prices", "RTX4090", "--provider", "pool", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertOneJson(out, d)
        self.assertEqual(d["errors"], [])
        self.assertTrue(d["offers"], d)
        o = d["offers"][0]
        self.assertEqual(set(o) >= {"provider", "id", "gpu", "dph", "where", "vram_gb", "disk_gb"}, True, o)
        self.assertEqual((o["provider"], o["gpu"], o["where"]), ("pool", "RTX 4090", "LogicPacks pool"))
        self.assertAlmostEqual(o["dph"], 0.35, places=4, msg="35 GPU credits/h x $0.01 (lp/money.py CREDIT_USD)")
        self.assertTrue(any(m == "GET" and p == "/v1/gpu/prices" and a is None for m, p, a in S["front_seen"]),
                        "prices are public: no key goes with them")

    def test_05_run_a_command_on_credits_then_it_stops(self):
        """lpc gpu RTX4090 --provider pool --yes --json -- nvidia-smi: rent on lpd (credits), wait for running, run, stop, final state"""
        fresh_account(200)
        n_launch = len(rows("select id from gpu_launches"))
        code, d, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json", "--", "nvidia-smi")
        self.assertEqual(code, 0, (out, err))
        self.assertOneJson(out, d)
        self.assertEqual({k for k in d} >= {"id", "provider", "provider_id", "gpu", "price_per_hour", "state", "ssh", "stop", "cost_so_far",
                                            "deadline", "idle_stop_minutes", "remote_exit_code", "output"}, True, d)
        self.assertRegex(d["id"], r"^gpu-")
        self.assertEqual((d["provider"], d["gpu"], d["state"], d["remote_exit_code"]), ("pool", "RTX 4090", "destroyed", 0))
        self.assertRegex(d["provider_id"], r"^gl_[a-f0-9]{12}$")
        self.assertIn("ran:nvidia-smi", d["output"])
        self.assertIsNone(d["ssh"], "no ssh line once it is destroyed")
        self.assertEqual(d["stop"], "lpc gpu stop " + d["id"])
        new = rows("select * from gpu_launches where id=?", d["provider_id"])
        self.assertEqual(len(rows("select id from gpu_launches")), n_launch + 1)
        self.assertEqual(len(new), 1)
        r = new[0]
        self.assertEqual((r["user_id"], r["gpu"], r["state"], r["end_reason"]), (uid(), "RTX 4090", "destroyed", "stopped by the user"))
        self.assertLessEqual(r["minutes"], 120, "lpc asked for what lpd allows (max_minutes), not its 4 h default")
        with open(os.path.join(S["home"], "ssh", "id_ed25519.pub")) as f:
            self.assertEqual(r["ssh_key_fp"], S["gpu"].key_fp(f.read().strip()), "the box got this computer's GPU key")
        self.assertFalse(S["vast"].instances, "the box is gone at the provider")
        res = [b for a, b in S["gw"].asked if a == "check" and b.get("ref") == d["provider_id"]]
        self.assertEqual(len(res), 1, "the key's worst case was reserved at the gateway once, before renting")
        self.assertEqual(res[0]["service"], "gpu")
        self.assertLessEqual(S["gpu"].balance(uid()), 200)
        with open(S["sshlog"]) as f:
            ssh = [json.loads(x) for x in f]
        self.assertTrue(any("%s@%s" % ("root", BOX_IP) in a and str(BOX_PORT) in a for a in ssh), "ssh went to lpd's ssh line (host, port, user)")

    def test_06_left_running_then_ls_and_stop(self):
        fresh_account(200)
        code, d, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertOneJson(out, d)
        self.assertEqual((d["state"], d["provider"]), ("running", "pool"))
        self.assertIn("root@%s" % BOX_IP, d["ssh"])
        self.assertIn("-p %d" % BOX_PORT, d["ssh"])
        self.assertLessEqual(d["deadline"], time.time() + 120 * 60 + 60, "the deadline is lpd's, not the local 4 h")
        self.assertAlmostEqual(d["price_per_hour"], 0.35, places=4, msg="the rate lpd says this person pays")
        gl = d["provider_id"]
        self.assertEqual(rows("select state from gpu_launches where id=?", gl)[0]["state"], "running")
        code, ls, out, err = lpc("gpu", "ls", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertEqual([x["id"] for x in ls["rentals"] if x["state"] != "destroyed"], [d["id"]])
        # a second one while this runs: lpd says 409, lpc says conflict (exit 8) and rents nothing
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual(code, 8, (out, err))
        self.assertEqual((e["ok"], e["error"]["code"]), (False, "conflict"))
        self.assertIn("already have a GPU running", e["error"]["message"])
        self.assertEqual(len(rows("select id from gpu_launches where state in ('creating','running')")), 1)
        code, st, out, err = lpc("gpu", "stop", d["id"], "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertOneJson(out, st)
        self.assertEqual((st["failed"], [x["id"] for x in st["stopped"]], st["stopped"][0]["state"]), (0, [d["id"]], "destroyed"))
        r = rows("select state, end_reason from gpu_launches where id=?", gl)[0]
        self.assertEqual((r["state"], r["end_reason"]), ("destroyed", "stopped by the user"))
        self.assertFalse(S["vast"].instances)
        stops = [b for a, b in S["gw"].asked if a == "check" and b.get("service") == "gpu" and b.get("ref") is None and b["spend"] is False]
        self.assertTrue(stops, "stopping and looking never spend the key's day")

    def test_07_no_credits_left(self):
        """lpd's 402 (not enough GPU credits) is exit 7 (limit), nothing rented"""
        set_gpu_credits(1)
        n = len(rows("select id from gpu_launches"))
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual(code, 7, (out, err))
        self.assertEqual((e["ok"], e["error"]["code"], e["exit_code"]), (False, "limit", 7))
        self.assertIn("not enough GPU credits", e["error"]["message"])
        self.assertEqual(len(rows("select id from gpu_launches")), n)
        self.assertFalse(S["vast"].instances)
        # once lpc knows the balance is 0 (lpc whoami), it says so itself without asking lpd to rent
        set_gpu_credits(0)
        self.assertEqual(lpc("whoami", "--json")[1]["credits"]["gpu_credits"], 0.0)
        posts = len([1 for m, p, a in S["front_seen"] if m == "POST" and p == "/v1/gpu/launch"])
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual((code, e["error"]["code"]), (7, "limit"), (out, err))
        self.assertIn("No gpu credits left", e["error"]["message"])
        self.assertEqual(len([1 for m, p, a in S["front_seen"] if m == "POST" and p == "/v1/gpu/launch"]), posts)

    def test_08_a_switched_off_key(self):
        """the gateway says no to the key: lpd 401, lpc not_signed_in (exit 3), nothing rented"""
        fresh_account(200)
        S["gw"].yes = False
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual(code, 3, (out, err))
        self.assertEqual(e["error"]["code"], "not_signed_in")
        self.assertIn("lpc login", e["error"].get("hint") or "")
        self.assertFalse(rows("select id from gpu_launches where state in ('creating','running')"))

    def test_09_api_down_says_so_plainly(self):
        """LogicPacks API not answering: exit 4 (api_unavailable), one JSON error, the words say it, nothing rented, no traceback"""
        fresh_account(200)
        n = len(rows("select id from gpu_launches"))
        for argv in (("gpu", "prices", "--provider", "pool", "--json"), ("gpu", "RTX4090", "--provider", "pool", "--yes", "--json")):
            for attempt in range(2):          # first: nothing known yet (the call fails); then: lpc's probe remembers the API is down
                code, e, out, err = lpc(*argv, env={"LPC_API_BASE": S["dead"]})
                self.assertEqual(code, 4, (argv, attempt, out, err))
                self.assertOneJson(out, e)
                self.assertEqual((e["ok"], e["error"]["code"], e["exit_code"]), (False, "api_unavailable", 4))
                self.assertRegex(e["error"]["message"], r"(?i)not answer|does not answer|isn't answering|not answering")
                self.assertNotIn("Traceback", out + err)
                time.sleep(0.5)
        self.assertEqual(len(rows("select id from gpu_launches")), n)
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json", env={"LPC_API_OFF": "1"})
        self.assertEqual((code, e["error"]["code"]), (4, "api_unavailable"), (out, err))

    def test_10_not_signed_in(self):
        code, e, out, err = lpc("gpu", "RTX4090", "--provider", "pool", "--yes", "--json", env={"LOGICPACKS_API_KEY": ""})
        self.assertEqual((code, e["error"]["code"]), (3, "not_signed_in"), (out, err))
        self.assertIn("lpc login", e["error"]["message"] + (e["error"].get("hint") or ""))

    def test_99_the_key_never_shows(self):
        """run last: the key is in no output, no lpd log line, not in lpd's database file, not in lpc's files"""
        self.assertTrue(S.get("outputs"))
        for o in S["outputs"]:
            self.assertNotIn(KEY, o)
        for line in S.get("logs", []):
            self.assertNotIn(KEY, line)
            self.assertNotIn(VAST_KEY, line)
        with open(os.path.join(os.environ["LPD_DATA"], "lpd.db"), "rb") as f:
            self.assertNotIn(KEY.encode(), f.read())
        for dp, _dn, fn in os.walk(S["home"]):
            for name in fn:
                with open(os.path.join(dp, name), "rb") as f:
                    self.assertNotIn(KEY.encode(), f.read(), os.path.join(dp, name))
        for call in S["vast"].calls:
            self.assertNotIn(KEY, json.dumps(call[3]), "the LogicPacks key never goes to the GPU provider or the box")


if __name__ == "__main__":
    unittest.main()
