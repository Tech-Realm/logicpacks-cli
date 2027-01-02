"""Key hosts (own + managed) and spend/quota caps, end to end on one machine:

  alice (owner) -> her own key host (a second LP_HOME running the real keyd relay in key-host mode)
               -> the managed host (sealer + router + per-owner injector), LP_MANAGED_URL pointed at it
  bob, carol (guests) call through `lp run` while alice's laptop keyd is STOPPED.

Checks: offline owner + hosted key works; offline owner + self-hosted key gives 503; a canary value never appears in any
host/managed file, log or backup copy; caps hard-stop with an agent-readable error; revoke works in every mode; turning a
host/managed off deletes the ciphertext; a grant accepted while the owner is offline is adopted only with her signature.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from helpers import ROOT, Echo, Registry, User, free_port, wait  # noqa: E402

sys.path.insert(0, ROOT)
from lp import caps  # noqa: E402
try:
    from lp.overlay import calllog  # noqa: F401  (call log from hand/overlay)
    HAVE_CALLLOG = True
except ImportError:
    HAVE_CALLLOG = False

CANARY = "sk-" + "lpCANARY" + "Zq81Xw72Vb63Nm54Lk45"
CANARY2 = "sk-" + "lpCANARY2" + "Aa11Bb22Cc33Dd44Ee55"


def call_script(url, env_name):
    return ("import os,sys,urllib.request,urllib.error;k=os.environ.get('%s','');"
            "req=urllib.request.Request('%s',data=('{\"k\":\"'+k+'\"}').encode(),headers={'Authorization':'Bearer '+k});\n"
            "try:\n  r=urllib.request.urlopen(req,timeout=60);print('STATUS',r.status);print(r.read().decode())\n"
            "except urllib.error.HTTPError as e:\n  print('STATUS',e.code);print(e.read().decode())\n") % (env_name, url)


def stream_script(url, env_name):
    return ("import os,urllib.request,urllib.error;k=os.environ.get('%s','');"
            "req=urllib.request.Request('%s',data=b'{\"model\":\"gpt-4o\",\"stream\":true}',headers={'Authorization':'Bearer '+k});\n"
            "try:\n  r=urllib.request.urlopen(req,timeout=60);print('STATUS',r.status);print(r.read().decode())\n"
            "except urllib.error.HTTPError as e:\n  print('STATUS',e.code);print(e.read().decode())\n") % (env_name, url)


def status_of(p):
    for line in p.stdout.splitlines():
        if line.startswith("STATUS "):
            return int(line.split()[1])
    return None


class LLM:
    """Fake OpenAI/Anthropic: answers with a usage block so caps can price the call."""

    def __init__(self, tokens_in=1000, tokens_out=1000):
        outer = self
        self.n = 0

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = self.rfile.read(n)
                outer.n += 1
                if b'"stream"' in req:      # OpenAI-style SSE, usage in the last chunk, sent in small pieces
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    sse = ('data: {"model":"gpt-4o","choices":[{"delta":{"content":"hi"}}]}\n\n'
                           'data: {"choices":[],"usage":{"prompt_tokens":%d,"completion_tokens":%d}}\n\ndata: [DONE]\n\n'
                           % (tokens_in, tokens_out)).encode()
                    for i in range(0, len(sse), 7):
                        self.wfile.write(sse[i:i + 7])
                        self.wfile.flush()
                    self.close_connection = True
                    return
                b = json.dumps({"id": "x", "model": "gpt-4o", "choices": [{"message": {"content": "hi"}}],
                                "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def free_port_pair():
    """p-1 and p both free (a keyd's proxy and relay port); p is returned."""
    import random
    import socket
    for _ in range(500):
        p = random.randrange(20001, 32000)
        ok = True
        for q in (p - 1, p):
            s = socket.socket()
            try:
                s.bind(("127.0.0.1", q))
            except OSError:
                ok = False
            finally:
                s.close()
        if ok:
            return p
    raise AssertionError("no free port pair")


def tree_bytes(*dirs):
    out = b""
    for root in dirs:
        for d, _, fs in os.walk(root):
            for f in fs:
                try:
                    with open(os.path.join(d, f), "rb") as fh:
                        out += fh.read()
                except OSError:
                    pass
    return out


class KeyHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.mkdtemp(prefix="lp-kh-")
        cls.cwd = os.path.join(cls.base, "cwd")   # lp runs here, never in the checkout (its git remote, a pack written there)
        os.makedirs(cls.cwd)
        cls.reg = Registry()
        cls.echo = Echo()
        cls.alice = User("alice", cls.reg.url, cls.base)
        cls.bob = User("bob", cls.reg.url, cls.base)
        cls.carol = User("carol", cls.reg.url, cls.base)
        for u in (cls.alice, cls.bob, cls.carol):
            u.cwd = cls.cwd
            u.env["LP_NO_DESKTOP_NOTIFY"] = "1"
            u.lp("login", "--handle", u.name)
        cls.alice.lp("key", "add", "ECHO_KEY", "--hosts", "127.0.0.1", input=CANARY + "\n")
        cls.alice.lp("key", "add", "LAPTOP_KEY", "--hosts", "127.0.0.1", input=CANARY2 + "\n")
        cls.procs = []
        # ---- alice's own key host: another LP_HOME on "another machine"
        cls.hosthome = os.path.join(cls.base, "alice-host")
        cls.hrelay = free_port()
        cls.henv = dict(cls.alice.env, LP_HOME=cls.hosthome, LP_KEYD_PORT=str(free_port()), LP_RELAY_PORT=str(cls.hrelay))
        pub = json.loads(urllib.request.urlopen(cls.reg.url + "/v1/users/alice").read())["pubkey"]
        regpub = json.loads(urllib.request.urlopen(cls.reg.url + "/v1/registry-key").read())["pub"]
        cls.hlp("keys", "host", "init", "--owner", "alice", "--owner-pubs=" + pub, "--registry", cls.reg.url,
                "--registry-pub=" + regpub, "--name", "pi", "--json")
        cls.hurl = "http://127.0.0.1:%d" % cls.hrelay
        cls.spawn(cls.henv, ["keys", "host", "serve", "--url", cls.hurl], os.path.join(cls.base, "host.out"))
        assert wait(lambda: cls.up(cls.hurl + "/v1/host/info"), 20), "own key host did not start"
        # ---- the managed host: sealer + router (the operator unseals it)
        cls.mdata = os.path.join(cls.base, "managed")
        os.makedirs(cls.mdata)
        # The router gives its first tenant the fixed ports 18000/18001 (one router per machine in production). Two runs
        # on one machine (pytest -n lanes, other worktrees' suites) then shared alice's injector: "403 bad owner signature"
        # from the other run's injector, "the idle injector did not stop" (the other one was busy). Give alice a free pair
        # up front, the way the router keeps it across restarts (tenants.json).
        with open(os.path.join(cls.mdata, "tenants.json"), "w") as f:
            json.dump({"alice": {"port": free_port_pair(), "created": int(time.time())}}, f)
        cls.sock = os.path.join(cls.base, "s.sock")
        cls.usock = os.path.join(cls.base, "u.sock")
        cls.mport = free_port()
        menv = dict(os.environ, PYTHONPATH=ROOT, LP_HOME=os.path.join(cls.base, "managed-ops"), LP_NO_UPDATE_CHECK="1",
                    LP_MANAGED_IDLE="5")
        cls.menv = menv
        cls.spawn(menv, ["keyhost", "sealer", "--registry-pub=" + regpub, "--socket", cls.sock, "--unseal-socket", cls.usock], os.path.join(cls.base, "sealer.out"))
        assert wait(lambda: os.path.exists(cls.usock), 10)
        k = json.loads(subprocess.run([sys.executable, "-m", "lp", "keyhost", "genkey"], env=menv, capture_output=True,
                                      text=True, cwd=cls.cwd).stdout)
        cls.mkey = k
        cls.unseal()
        cls.spawn(menv, ["keyhost", "router", "--port", str(cls.mport), "--data", cls.mdata, "--socket", cls.sock,
                         "--registry", cls.reg.url, "--registry-pub=" + regpub], os.path.join(cls.base, "router.out"))
        cls.murl = "http://127.0.0.1:%d" % cls.mport
        assert wait(lambda: cls.up(cls.murl + "/v1/health"), 20)
        for u in (cls.alice, cls.bob, cls.carol):
            u.env.update(LP_MANAGED_URL=cls.murl, LP_MANAGED_DEV="1")
        cls.alice.env["LP_MANAGED_X_PUB"] = k["x_pub"]
        cls.bob.lp("keyd", "start")
        cls.carol.lp("keyd", "start")

    @classmethod
    def unseal(cls):
        p = subprocess.run([sys.executable, "-m", "lp", "keyhost", "unseal", "--unseal-socket", cls.usock, "--expect-pub=" + cls.mkey["x_pub"]], env=cls.menv, input=cls.mkey["x_priv"] + "\n", capture_output=True, text=True, cwd=cls.cwd)
        assert p.returncode == 0, p.stderr + p.stdout

    @classmethod
    def hlp(cls, *args, check=True):
        p = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=cls.henv, capture_output=True, text=True, cwd=cls.cwd,
                           timeout=60)
        if check and p.returncode:
            raise AssertionError("host lp %s: %s %s" % (args, p.stdout, p.stderr))
        return p

    @classmethod
    def spawn(cls, env, args, out):
        f = open(out, "ab")
        cls.procs.append(subprocess.Popen([sys.executable, "-m", "lp"] + args, env=env, stdout=f, stderr=f, cwd=cls.cwd,
                                          start_new_session=True))

    @staticmethod
    def up(url):
        try:
            return urllib.request.urlopen(url, timeout=3).status == 200
        except Exception:
            return False

    @classmethod
    def tearDownClass(cls):
        for u in (cls.alice, cls.bob, cls.carol):
            u.stop()
        for p in cls.procs:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
        # tenant keyds started by the router
        subprocess.run(["pkill", "-f", cls.mdata], capture_output=True)
        cls.echo.close()
        cls.reg.close()
        shutil.rmtree(cls.base, ignore_errors=True)

    # ------------------------------------------------------------ helpers
    def guest_call(self, user, key, path="/x"):
        user.lp("keys", "--json")          # refresh remote.json (where the key is served from)
        p = user.lp("run", "--keys", key, "--", sys.executable, "-c", call_script(self.echo.url + path, key), check=False)
        return status_of(p), p.stdout + p.stderr

    def expect_call(self, user, key, path, want):
        st, out = self.guest_call(user, key, path)
        if st != want:       # what the host/router said, and their logs: a red run says why
            logs = ""
            for name in ("router.out", "sealer.out", "host.out", "host2.out"):
                f = os.path.join(self.base, name)
                if os.path.isfile(f):
                    with open(f, errors="replace") as fh:
                        logs += "\n--- %s (tail)\n%s" % (name, fh.read()[-4000:])
            for d, _, fs in os.walk(os.path.join(self.mdata, "tenants")):
                for fn in fs:
                    if fn == "keyd.out" or fn.endswith(".log"):
                        with open(os.path.join(d, fn), errors="replace") as fh:
                            logs += "\n--- %s (tail)\n%s" % (os.path.relpath(os.path.join(d, fn), self.base), fh.read()[-6000:])
            self.fail("%s %s via %s: %s, not %s\n%s%s" % (user.name, key, path, st, want, out[-1500:], logs))
        return st

    def alice_offline(self):
        self.alice.lp("host", "down", check=False)
        self.alice.lp("keyd", "stop", check=False)

    def canary_sweep(self, *dirs):
        blob = tree_bytes(*dirs)
        for v in (CANARY, CANARY2):
            for form in (v.encode(), __import__("base64").b64encode(v.encode())):
                self.assertNotIn(form, blob, "plaintext key found in %s" % (dirs,))

    # ------------------------------------------------------------ the scenario
    def test_key_hosts_end_to_end(self):
        """One scenario, steps in order: each step builds on the grants, caps and hosts the earlier ones left. They were nine
        test_0N methods sharing class state; pytest -n (xdist) hands the methods of one class to different workers, each with
        its own setUpClass, so a step ran without the ones before it (caps on a key never shared, a revoke of a grant that
        was never made: test_04/05/06/08/09 red under -n6, green alone)."""
        steps = sorted(n for n in dir(self) if n.startswith("step_"))
        self.assertEqual(len(steps), 9, steps)
        for name in steps:
            try:
                getattr(self, name)()
            except unittest.SkipTest:
                raise                   # a step that skips skips the scenario; it is not a failure
            except Exception as e:
                raise AssertionError("step %s failed: %s" % (name, e)) from e

    # ------------------------------------------------------------ steps
    def step_01_offline_selfhosted_is_503(self):
        self.alice.lp("share", "LAPTOP_KEY", "@bob", "--ttl", "1h")
        self.bob.accept_invites()
        self.alice_offline()
        st, out = self.guest_call(self.bob, "LAPTOP_KEY")
        self.assertEqual(st, 503, out)
        self.assertIn("host online", out)

    def step_02_own_host_works_with_owner_offline(self):
        self.alice.lp("keys", "host", "add", self.hurl, "--name", "pi")
        self.alice.lp("keys", "host", "on", "ECHO_KEY", "--host", "pi")
        self.alice.lp("share", "ECHO_KEY", "@bob", "--ttl", "1h")
        self.bob.accept_invites()
        self.alice.lp("keys", "host", "sync")          # the new grant reaches the host (it could also adopt it itself)
        self.alice_offline()
        n = len(self.echo.seen)
        st, out = self.guest_call(self.bob, "ECHO_KEY", "/own")
        self.assertEqual(st, 200, out)
        self.assertIn(CANARY, json.dumps(self.echo.seen[n:]))      # the real value reached the API ...
        self.assertNotIn(CANARY, out)                               # ... and never the guest
        self.assertNotIn(CANARY.encode(), self.bob.files_text())
        self.canary_sweep(self.hosthome)                            # host disk: ciphertext only
        s = json.loads(self.alice.lp("keys", "status", "--json").stdout)
        row = [r for r in s["keys"] if r["key"] == "ECHO_KEY"][0]
        self.assertEqual((row["served_from"], row["works_when_laptop_off"]), ("own", True))
        if HAVE_CALLLOG:
            calls = tree_bytes(os.path.join(self.alice.home, "calls"))
            self.assertIn(b"host:pi", calls)                        # the host's call log came back to the owner

    def step_03_grant_accepted_while_owner_offline_is_adopted(self):
        self.alice.lp("share", "ECHO_KEY", "@carol", "--ttl", "1h")
        self.alice_offline()
        self.carol.accept_invites()                                 # alice's laptop is off now
        st, out = self.guest_call(self.carol, "ECHO_KEY", "/adopt")
        self.assertEqual(st, 200, out)

    def step_04_caps_hard_stop_on_host(self):
        self.alice.lp("keys", "cap", "ECHO_KEY", "@bob", "--requests", "2")
        self.alice_offline()
        codes = [self.guest_call(self.bob, "ECHO_KEY", "/cap%d" % i) for i in range(3)]
        self.assertEqual([c for c, _ in codes[:2]], [200, 200], codes)
        st, out = codes[2]
        self.assertEqual(st, 429, out)
        body = json.loads(out.split("\n", 1)[1].strip().splitlines()[0])
        e = body["error"]
        self.assertEqual((e["type"], e["retry"], e["rule"]), ("logicpacks_cap_reached", False, "cap.bob.day"))
        self.assertIn("Do not retry", e["next_step"])
        self.assertIn("@alice", e["next_step"])
        # carol has no cap
        self.expect_call(self.carol, "ECHO_KEY", "/carol", 200)
        self.alice.lp("keys", "cap", "ECHO_KEY", "@bob", "--rm")
        self.expect_call(self.bob, "ECHO_KEY", "/after", 200)
        ev = self.alice.lp("keys", "status").stdout
        self.assertIn("CAP HIT", ev)

    def step_05_revoke_on_host(self):
        self.alice.lp("revoke", "ECHO_KEY", "--from", "@carol")
        self.alice_offline()
        n = len(self.echo.seen)
        st, out = self.guest_call(self.carol, "ECHO_KEY", "/revoked")
        # refused at the host, or lp run stops before starting the app ("revoked by its owner")
        self.assertTrue(st == 403 or "missing keys: ECHO_KEY" in out or "revoked by its owner" in out, out)
        self.assertNotIn(CANARY, json.dumps(self.echo.seen[n:]))

    def step_06_managed_on_offline_works_off_deletes(self):
        self.alice.lp("keys", "host", "off", "ECHO_KEY")
        self.assertFalse(os.path.exists(os.path.join(self.hosthome, "sealed", "ECHO_KEY.lpk")))   # ciphertext gone from own host
        r = self.alice.lp("keys", "managed", "on", "ECHO_KEY", "--yes", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not switched on", r.stderr)           # managed is opt-in per owner (operator flag, no billing yet)
        subprocess.run([sys.executable, "-m", "lp", "keyhost", "allow", "@alice", "--data", self.mdata], env=self.menv, cwd=self.cwd,
                       capture_output=True, check=True)
        self.alice.lp("keys", "managed", "on", "ECHO_KEY", "--yes")
        self.alice_offline()
        n = len(self.echo.seen)
        st, out = self.guest_call(self.bob, "ECHO_KEY", "/managed")
        self.assertEqual(st, 200, out)
        self.assertIn(CANARY, json.dumps(self.echo.seen[n:]))
        tenant = os.path.join(self.mdata, "tenants", "alice")
        self.assertTrue(os.path.exists(os.path.join(tenant, "sealed", "ECHO_KEY.lpk")))
        # canary sweep: tenant store, router + sealer logs, a "backup" copy of the data dir, the registry DB
        bk = os.path.join(self.base, "managed-backup")
        shutil.copytree(self.mdata, bk)
        self.canary_sweep(self.mdata, bk, os.path.join(self.base, "router.out"), os.path.join(self.base, "sealer.out"),
                          self.reg.dir, self.hosthome)
        # managed calls are in the owner's call log
        self.alice.lp("keys", "managed", "log")
        if HAVE_CALLLOG:
            self.assertIn(b"host:managed", tree_bytes(os.path.join(self.alice.home, "calls")))
        # caps work the same on the managed host
        self.alice.lp("keys", "cap", "ECHO_KEY", "@bob", "--requests", "2")   # bob already used 1 today here
        self.alice_offline()
        self.expect_call(self.bob, "ECHO_KEY", "/m1", 200)
        self.expect_call(self.bob, "ECHO_KEY", "/m2", 429)
        self.alice.lp("keys", "cap", "ECHO_KEY", "@bob", "--rm")
        # an idle injector stops itself (LP_MANAGED_IDLE=5 here) and comes back on the next call
        import socket
        with open(os.path.join(self.mdata, "tenants.json")) as f:
            tport = json.load(f)["alice"]["port"]

        def injector_stopped():
            try:
                socket.create_connection(("127.0.0.1", tport), timeout=1).close()
                return False
            except OSError:
                return True
        # idle 5 s + its watchdog tick; a loaded machine can be later than 16 s, so look again (8 s apart: longer than the
        # idle time, so a look can never keep it awake) for up to ~90 s instead of one look at 16 s
        stopped = False
        for wait_s in [16] + [8] * 9:
            time.sleep(wait_s)
            stopped = injector_stopped()
            if stopped:
                break
        self.assertTrue(stopped, "the idle injector on port %d did not stop itself" % tport)   # costs nothing while idle
        self.expect_call(self.bob, "ECHO_KEY", "/wake", 200)
        # sealed managed host: calls refused (no key in memory), nothing leaks
        subprocess.run([sys.executable, "-m", "lp", "keyhost", "seal", "--unseal-socket", self.usock], env=self.menv, cwd=self.cwd)
        self.alice_offline()
        st, out = self.guest_call(self.bob, "ECHO_KEY", "/sealed")
        self.assertNotEqual(st, 200, out)
        self.unseal()
        self.expect_call(self.bob, "ECHO_KEY", "/unsealed", 200)
        # revoke works on managed too
        self.alice.lp("share", "ECHO_KEY", "@carol", "--ttl", "1h")
        self.carol.accept_invites()
        self.alice.lp("revoke", "ECHO_KEY", "--from", "@bob")
        self.alice_offline()
        n = len(self.echo.seen)
        self.guest_call(self.bob, "ECHO_KEY", "/mrev")
        self.assertNotIn(CANARY, json.dumps(self.echo.seen[n:]))
        self.expect_call(self.carol, "ECHO_KEY", "/mcarol", 200)
        # off: ciphertext deleted, back to self-hosted (so 503 with the laptop off)
        out = self.alice.lp("keys", "managed", "off", "ECHO_KEY").stdout
        self.assertIn("deleted", out)
        self.assertFalse(os.path.exists(os.path.join(tenant, "sealed", "ECHO_KEY.lpk")))
        self.assertFalse(os.path.exists(tenant))              # last managed key off: the whole tenant is gone
        with open(os.path.join(self.mdata, "tenants.json")) as f:
            self.assertNotIn("alice", json.load(f))
        self.alice_offline()
        self.expect_call(self.carol, "ECHO_KEY", "/back", 503)

    def step_07_self_cap_usd_on_laptop(self):
        llm = LLM(tokens_in=100000, tokens_out=100000)          # gpt-4o: $0.25 in + $1.00 out per call
        self.alice.lp("key", "add", "OPENAI_TEST", "--hosts", "127.0.0.1", input="sk-" + "openaiTEST" + "x" * 30 + "\n")
        self.alice.lp("keys", "cap", "OPENAI_TEST", "--say", "cap me at $2 a day")
        self.alice.lp("keyd", "start")
        # the test LLM is not api.openai.com, so price it like one: the owner's own per-call estimate
        self.alice.lp("keys", "cap", "OPENAI_TEST", "--price-per-call", "0.9")
        res = []
        for i in range(4):
            p = self.alice.lp("run", "--keys", "OPENAI_TEST", "--", sys.executable, "-c",
                              call_script("http://127.0.0.1:%d/v1/chat/completions" % llm.port, "OPENAI_TEST"), check=False)
            res.append(status_of(p))
        self.assertEqual(res[:2], [200, 200], res)
        self.assertEqual(res[2:], [429, 429], res)
        self.assertEqual(llm.n, 2)                               # the stopped calls never reached the provider


    def step_08_streamed_usd_cap_and_endpoint_rules_on_host(self):
        """Own host, owner offline: a $ cap priced from STREAMED usage (SSE, split mid-line) stops the 3rd call; an overlay
        endpoint rule signed by the owner is enforced by the host; both land in the host's call log, which the owner pulls."""
        llm = LLM(tokens_in=100000, tokens_out=100000)            # priced below at $10/M in and out: $2.00 per call
        price = os.path.join(self.base, "pricing.json")
        with open(price, "w") as f:
            json.dump({"llm": {"127.0.0.1": {"usage": "openai", "default": {"in": 10.0, "out": 10.0}, "models": {}}}}, f)
        self.hlp("keyd", "stop", check=False)
        for p in list(self.procs):
            if "serve" in " ".join(p.args):
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(10)
        type(self).henv = dict(self.henv, LP_CAPS_PRICING=price)
        self.spawn(self.henv, ["keys", "host", "serve", "--url", self.hurl], os.path.join(self.base, "host2.out"))
        assert wait(lambda: self.up(self.hurl + "/v1/host/info"), 20)
        self.alice.lp("key", "add", "LLM_KEY", "--hosts", "127.0.0.1", input="sk-" + "lpCANARY3" + "x" * 30 + "\n")
        self.alice.lp("keys", "host", "on", "LLM_KEY", "--host", "pi")
        self.alice.lp("share", "LLM_KEY", "@bob", "--ttl", "1h")
        self.bob.accept_invites()
        self.alice.lp("keys", "cap", "LLM_KEY", "--say", "cap bob at $3 a day")
        r = self.alice.lp("overlay", "rule", "add", "LLM_KEY", "--deny", "POST /v1/blocked", "--for", "@bob", check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.alice.lp("keys", "host", "sync")
        self.alice_offline()
        url = "http://127.0.0.1:%d/v1/chat/completions" % llm.port
        res = []
        for i in range(3):
            self.bob.lp("keys", "--json")
            p = self.bob.lp("run", "--keys", "LLM_KEY", "--", sys.executable, "-c", stream_script(url, "LLM_KEY"), check=False)
            res.append((status_of(p), p.stdout[-1500:] + p.stderr[-300:]))
        self.assertEqual([s for s, _ in res], [200, 200, 429], res)
        self.assertIn("[DONE]", res[0][1])                         # the stream came through whole
        self.assertIn("logicpacks_cap_reached", res[2][1])
        self.assertEqual(llm.n, 2)                                  # the stopped call never reached the provider
        self.alice.lp("keys", "cap", "LLM_KEY", "@bob", "--rm")
        self.alice.lp("keys", "host", "sync")
        p = self.bob.lp("run", "--keys", "LLM_KEY", "--", sys.executable, "-c",
                        call_script("http://127.0.0.1:%d/v1/blocked" % llm.port, "LLM_KEY"), check=False)
        self.assertEqual(status_of(p), 403, p.stdout + p.stderr)   # endpoint rule held on the host, owner offline
        self.assertEqual(llm.n, 2)
        self.alice.lp("keys", "host", "log")
        rows = [json.loads(x) for x in tree_bytes(os.path.join(self.alice.home, "calls")).decode().splitlines() if x.strip()]
        mine = [r for r in rows if r.get("key") == "LLM_KEY" and r.get("via") == "host:pi"]
        self.assertEqual(sorted(r["decision"] for r in mine), ["allow", "allow", "deny", "quota"], mine)
        self.canary_sweep(self.hosthome)
        self.alice.lp("keys", "host", "off", "LLM_KEY")


    def step_09_sealer_isolates_owners(self):
        """The sealer itself gives a data key only for a registry-signed, unexpired ticket for THAT owner's key: a fault in
        one owner's injector (same machine) cannot unseal another owner's keys."""
        script = ("import json;from lp import client;r=client.Registry();"
                  "g=[x for x in r.get('/v1/grants',auth=True)['received'] if x['key']=='ECHO_KEY' and not x.get('revoked')][0];"
                  "print(r.request('POST','/v1/tickets',{'grant':g['id']},auth=True)['ticket'])")
        t = subprocess.run([sys.executable, "-c", script], env=self.carol.env, cwd=self.cwd, capture_output=True, text=True)
        ticket = t.stdout.strip()
        self.assertTrue(ticket, t.stderr)
        from lp import keyhost
        E = keyhost.new_x25519()[1]

        def ask(owner, name, tk):
            try:
                return keyhost.sealer_ask(self.sock, {"op": "dk", "owner": owner, "name": name, "E": keyhost.b64e(E), "ticket": tk})
            except Exception as e:
                return str(e)
        self.assertIsInstance(ask("alice", "ECHO_KEY", ticket), bytes)              # alice's injector, carol's call: allowed
        self.assertIn("another owner", ask("mallory", "ECHO_KEY", ticket))           # tenant "mallory" replays it: refused
        self.assertIn("another owner", ask("bob", "ECHO_KEY", ticket))
        self.assertIn("another key", ask("alice", "LAPTOP_KEY", ticket))            # other key of the same owner: refused
        self.assertIn("required", ask("alice", "ECHO_KEY", None))                   # no ticket: refused
        payload, sig = ticket.split(".", 1)
        forged = keyhost.b64e(json.dumps(dict(json.loads(keyhost.b64d(payload)), owner="bob")).encode()) + "." + sig
        self.assertIn("bad ticket signature", ask("bob", "ECHO_KEY", forged))        # edited claims: refused
        from lp import ed25519, client
        sk, _ = ed25519.generate()
        own = client.b64e(json.dumps({"owner": "bob", "key": "ECHO_KEY", "exp": time.time() + 60}).encode())
        self.assertIn("bad ticket signature", ask("bob", "ECHO_KEY", own + "." + client.b64e(ed25519.sign(sk, own.encode()))))


class RegistryAsMainTests(unittest.TestCase):
    """The registry runs as `python3 -m registry.server` (__main__): errors raised from the keyhost routes must still be
    HTTP errors there, not 500s."""

    def test_status_404_when_run_as_main(self):
        if not os.path.isfile(os.path.join(ROOT, "registry", "server.py")):
            self.skipTest("needs the registry server (hosted, not in this repository)")
        d = tempfile.mkdtemp()
        port = free_port()
        p = subprocess.Popen([sys.executable, "-m", "registry.server", "--host", "127.0.0.1", "--port", str(port), "--data", d],
                             cwd=d, env=dict(os.environ, PYTHONPATH=ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(wait(lambda: KeyHostTests.up("http://127.0.0.1:%d/" % port), 15))
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen("http://127.0.0.1:%d/v1/grants/nope/status" % port, timeout=5)
            self.assertEqual(c.exception.code, 404)
            with self.assertRaises(urllib.error.HTTPError) as c:
                urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:%d/v1/keyhosts/alice/h_abcdef12/url" % port,
                                                              data=b"{}", method="PUT"), timeout=5)
            self.assertEqual(c.exception.code, 404)
        finally:
            p.terminate()
            p.wait(10)
            shutil.rmtree(d, ignore_errors=True)


class CapUnitTests(unittest.TestCase):
    def test_phrases(self):
        self.assertEqual(caps.parse_phrase("cap Sara at $5 a day"), {"who": "@sara", "usd": 5.0, "requests": None, "period": "day"})
        self.assertEqual(caps.parse_phrase("200 calls a month for @dev_1"),
                         {"who": "@dev_1", "usd": None, "requests": 200, "period": "month"})
        self.assertEqual(caps.parse_phrase("everyone $1.50 daily")["who"], "*")

    def test_costs(self):
        oa = {"prompt_tokens": 1000000, "completion_tokens": 1000000}
        self.assertAlmostEqual(caps.usage_cost("api.openai.com", oa, "gpt-4o-2024-08-06"), 12.5)
        an = {"input_tokens": 1000000, "output_tokens": 1000000}
        self.assertAlmostEqual(caps.usage_cost("api.anthropic.com", an, "claude-opus-5-5"), 24.0)
        m = caps.Meter("api.anthropic.com")
        m.feed(b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-sonnet-5-5","usage":{"input_tokens":1000000,"output_tokens":1}}}\n\n')
        m.feed(b'data: {"type":"message_delta","usage":{"output_tokens":1000000}}\n\n')
        self.assertAlmostEqual(m.cost(), 12.0)
        m = caps.Meter("api.openai.com")
        m.feed(b'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"hi"}}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":1000000,"completion_tokens":1000000}}\n\n')
        self.assertAlmostEqual(m.cost(), 0.75)
        self.assertGreater(caps.model_price("api.openai.com", "brand-new-model")["in"], 5)    # unknown: priced high
        # SSE split at every byte boundary still prices the same
        sse = b'data: {"model":"gpt-4o-mini","choices":[{"delta":{"content":"hi"}}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":1000000,"completion_tokens":1000000}}\n\n'
        m = caps.Meter("api.openai.com")
        for i in range(len(sse)):
            m.feed(sse[i:i + 1])
        self.assertAlmostEqual(m.cost(), 0.75)
        usd, what = caps.per_call_usd(None, "POST", "api.stripe.com", "/v1/payment_intents", [("Content-Type", "application/x-www-form-urlencoded")], b"amount=10000&currency=usd")
        self.assertAlmostEqual(usd, 3.20)


if __name__ == "__main__":
    unittest.main()
