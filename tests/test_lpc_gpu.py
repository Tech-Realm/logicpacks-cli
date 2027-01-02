"""lpc gpu (lp/gpurent): pick -> confirm -> rent -> wait -> ssh -> "Stop the GPU?", against a fake Vast API, a fake ssh client
and a fake LogicPacks pool. The guard-script tests run on Linux only (they need /dev/pts and GNU stat)."""
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp.util import LpError  # noqa: E402

SECRET = "9c1f77ab" + "z" * 56   # shaped like a Vast key; must never show up in output or files

FAKE_SSH = r'''
import json, os, sys, time
log = os.environ["FAKE_SSH_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[-1]
mode = os.environ.get("FAKE_SSH_MODE", "")
if "-t" in sys.argv[1:3]:
    if mode == "hup":
        import signal; os.kill(os.getppid(), signal.SIGHUP); time.sleep(2)
    if mode == "gone":
        import urllib.request
        urllib.request.urlopen(urllib.request.Request(os.environ["FAKE_VAST_URL"] + "/_end", method="POST")).read()
    sys.exit(int(os.environ.get("FAKE_SSH_RC", "0")))
if "guard" in cmd:
    print("guard-missing" if mode == "noguard" else "guard-ok")
    sys.exit(0)
if cmd == "true":
    sys.exit(1 if mode == "nossh" else 0)
print("ran:" + cmd)
'''


class FakeVast:
    def __init__(self, credit=50.0, loading_polls=1):
        self.credit = credit
        self.instances = {}
        self.calls = []
        self.taken = set()
        self.next_id = 7000
        self.loading_polls = loading_polls
        self.polls = {}
        self.offers = [
            {"id": 11, "gpu_name": "RTX 4090", "dph_total": 0.52, "geolocation": "Norway, NO", "reliability2": 0.995, "gpu_ram": 24564},
            {"id": 12, "gpu_name": "RTX 4090", "dph_total": 0.31, "geolocation": "Sichuan, CN", "reliability2": 0.99, "gpu_ram": 24564},
            {"id": 13, "gpu_name": "RTX 4090", "dph_total": 0.38, "geolocation": "Texas, US", "reliability2": 0.991, "gpu_ram": 24564},
            {"id": 14, "gpu_name": "RTX 3060", "dph_total": 0.07, "geolocation": "Ohio, US", "reliability2": 0.99, "gpu_ram": 12288},
        ]
        outer = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}

            def _auth(self):
                return self.headers.get("Authorization") == "Bearer " + SECRET

            def _inst(self, iid):
                i = outer.instances.get(iid)
                if not i:
                    return None
                n = outer.polls[iid] = outer.polls.get(iid, 0) + 1
                if n > outer.loading_polls:
                    i.update({"actual_status": "running", "public_ipaddr": "203.0.113.9 ", "ports": {"22/tcp": [{"HostPort": "40022"}]}})
                return i

            def do_GET(self):
                outer.calls.append(("GET", self.path, None))
                if not self._auth():
                    return self._send(401, {"error": "auth"})
                if self.path.startswith("/users/current"):
                    return self._send(200, {"credit": outer.credit})
                if self.path == "/instances/":
                    return self._send(200, {"instances": list(outer.instances.values())})
                if self.path.startswith("/instances/"):
                    return self._send(200, {"instances": self._inst(int(self.path.strip("/").split("/")[1]))})
                self._send(404, {})

            def do_POST(self):
                b = self._body()
                outer.calls.append(("POST", self.path, b))
                if self.path == "/_end":          # the box ends itself (guard)
                    outer.instances.clear()
                    return self._send(200, {})
                if not self._auth():
                    return self._send(401, {"error": "auth"})
                if self.path == "/bundles/":
                    want = (b.get("gpu_name") or {}).get("eq")
                    return self._send(200, {"offers": [o for o in outer.offers if not want or o["gpu_name"] == want]})
                if self.path.endswith("/ssh/"):
                    return self._send(200, {"success": True})
                self._send(404, {})

            def do_PUT(self):
                b = self._body()
                outer.calls.append(("PUT", self.path, b))
                oid = int(self.path.strip("/").split("/")[1])
                if oid in outer.taken:
                    return self._send(400, {"success": False, "msg": "error 404/3603: no_such_ask"})
                iid = outer.next_id
                outer.next_id += 1
                o = [x for x in outer.offers if x["id"] == oid][0]
                outer.instances[iid] = {"id": iid, "label": b["label"], "actual_status": "loading", "status_msg": "pulling image",
                                        "gpu_name": o["gpu_name"], "dph_total": o["dph_total"], "start_date": time.time(),
                                        "_onstart": b["onstart"], "_image": b["image"], "_offer": oid}
                return self._send(200, {"success": True, "new_contract": iid})

            def do_DELETE(self):
                outer.calls.append(("DELETE", self.path, None))
                outer.instances.pop(int(self.path.strip("/").split("/")[1]), None)
                self._send(200, {"success": True})

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]

    def deletes(self):
        return [c for c in self.calls if c[0] == "DELETE"]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakePool:
    """the LogicPacks GPU API (/v1/gpu) as PoolRental sees it"""

    def __init__(self):
        self.launches = {}
        self.calls = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/prices":
            return {"models": [{"gpu": "RTX 4090", "available": 3, "vram_gb": 24, "lowest_credits_h": 60},
                               {"gpu": "RTX 3090", "available": 0}]}
        if path == "/launch" and method == "POST":
            self.launches["gl_abc123"] = {"id": "gl_abc123", "state": "running", "gpu": body["gpu"], "ssh": "ssh -p 2200 root@198.51.100.4"}
            return dict(self.launches["gl_abc123"])
        if path.startswith("/launch/") and path.endswith("/stop"):
            self.launches[path.split("/")[2]]["state"] = "destroyed"
            return {"id": path.split("/")[2], "state": "destroyed"}
        if path.startswith("/launch/"):
            return dict(self.launches[path.split("/")[2]])
        raise LpError("fake pool: %s %s" % (method, path))


class Base(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpcgpu-")
        self.env0 = dict(os.environ)
        self.cwd0 = os.getcwd()          # lpc gpu --json writes its note (GPU-ACCESS.md) in the folder it runs in: a throwaway one
        self.work = os.path.join(self.home, "work")
        os.makedirs(self.work)
        os.chdir(self.work)
        os.environ.update({"LP_HOME": self.home, "LP_MACHINE_NO_REAP": "1", "LPC_GPU_POLL_S": "0.01", "LP_MASTER_BACKEND": "file"})
        for k in ("LP_AGENT", "VAST_API_KEY", "FAKE_SSH_MODE", "FAKE_SSH_RC"):
            os.environ.pop(k, None)
        self.fake = FakeVast()
        os.environ["LP_VAST_BASE"] = self.fake.url
        os.environ["FAKE_VAST_URL"] = self.fake.url
        self.sshlog = os.path.join(self.home, "ssh.log")
        fs = os.path.join(self.home, "fake_ssh.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        os.environ["FAKE_SSH_LOG"] = self.sshlog
        os.environ["LPC_SSH"] = json.dumps([sys.executable, fs])
        from lp.gpurent import providers, session
        from lp.machine.vastapi import Vast
        providers.reset()
        self.vast = providers.VastRental(api=Vast(base=self.fake.url, key=SECRET))
        providers.set_provider("vast", self.vast)
        self.pool = providers.PoolRental(call=FakePool(), signed_in=lambda: False, answers=lambda: False)
        providers.set_provider("pool", self.pool)
        self._timeouts = (session.START_TIMEOUT, session.SSH_TIMEOUT)
        self.out = io.StringIO()

    def tearDown(self):
        from lp.gpurent import providers, session
        session.START_TIMEOUT, session.SSH_TIMEOUT = self._timeouts
        providers.reset()
        self.fake.close()
        os.environ.clear()
        os.environ.update(self.env0)
        os.chdir(self.cwd0)
        shutil.rmtree(self.home, ignore_errors=True)

    def answers(self, *seq):
        q = list(seq)
        asked = []

        def ask(question):
            asked.append(question)
            return q.pop(0) if q else ""
        ask.asked = asked
        return ask

    def ssh_calls(self):
        if not os.path.exists(self.sshlog):
            return []
        with open(self.sshlog) as f:
            return [json.loads(l) for l in f if l.strip()]

    def start(self, gpu="RTX4090", ask=None, **kw):
        from lp.gpurent import session
        return session.start(gpu, out=self.out, ask=ask or self.answers(), **kw)

    def no_secret_anywhere(self):
        self.assertNotIn(SECRET, self.out.getvalue())
        for dp, _, fs in os.walk(self.home):
            for f in fs:
                with open(os.path.join(dp, f), errors="replace") as fh:
                    self.assertNotIn(SECRET, fh.read(), f)


class TestStart(Base):
    def test_happy_path_cheapest_reliable_offer_ssh_then_stop_by_default(self):
        from lp.machine import store
        ask = self.answers("", "")      # Rent it? [Y/n] -> yes; Stop the GPU? [Y/n] -> yes (the default)
        r = self.start(ask=ask)
        out = self.out.getvalue()
        # the price came first, then exactly two questions
        self.assertIn("RTX 4090 on Vast.ai (your key): $0.380/h", out)        # 0.31 is in CN (excluded), 0.52 costs more
        self.assertEqual(len(ask.asked), 2)
        self.assertTrue(ask.asked[0].startswith("Rent it?"))
        self.assertRegex(ask.asked[1], r"^Stop the GPU\? \(cost so far \$\d\.\d{3}\) \[Y/n\] $")
        put = self.fake.puts()
        self.assertEqual(len(put), 1)
        self.assertEqual(put[0][1], "/asks/13/")
        body = put[0][2]
        self.assertTrue(body["label"].startswith("lpbox-gpu-"), body["label"])
        self.assertIn("LP_TTY_ACTIVE=1", body["onstart"])
        self.assertIn("LP_IDLE_SEC=1800", body["onstart"])               # 30 min default idle stop
        self.assertEqual(body["image"], "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime")
        q = [c[2] for c in self.fake.calls if c[1] == "/bundles/"][0]
        self.assertEqual(q["cuda_max_good"], {"gte": 12.4})              # hosts whose driver can start CUDA 12.4 images
        self.assertEqual(q["reliability2"], {"gt": 0.98})
        # it stopped, and Vast confirmed it gone
        self.assertEqual(r["state"], "destroyed")
        self.assertEqual(len(self.fake.deletes()), 1)
        self.assertEqual(self.fake.instances, {})
        rec = store.load(r["id"])
        self.assertEqual(rec["state"], "destroyed")
        self.assertEqual(rec["image"], "lpc-gpu")
        self.assertIn("Stopped %s" % r["id"], out)
        self.assertRegex(out, r"cost \$\d\.\d{3}")
        # ssh: the user's own lpc key, nothing from their ssh config, an interactive pty that registers as an lp job
        calls = self.ssh_calls()
        inter = [c for c in calls if c[0] == "-t"]
        self.assertEqual(len(inter), 1)
        a = inter[0]
        key = os.path.join(self.home, "ssh", "id_ed25519")
        self.assertTrue(os.path.exists(key) and os.path.exists(key + ".pub"))
        self.assertEqual(a[a.index("-i") + 1], key)
        self.assertEqual(a[a.index("-F") + 1], "none")
        self.assertIn("IdentitiesOnly=yes", a)
        self.assertIn("root@203.0.113.9", a)
        self.assertEqual(a[a.index("-p") + 1], "40022")
        self.assertIn("/run/lp/jobs/lpc-ssh-$$.pid", a[-1])
        self.assertTrue(any("guard" in c[-1] for c in calls))
        # its known_hosts went with it
        self.assertFalse(os.path.exists(os.path.join(self.home, "ssh", "known_hosts." + r["id"])))
        self.no_secret_anywhere()

    def test_keep_running_then_ls_and_stop_all(self):
        from lp.gpurent import cli
        r = self.start(ask=self.answers("", "n"))
        out = self.out.getvalue()
        self.assertEqual(r["state"], "running")
        self.assertIn("Still running: RTX 4090 at $0.380/h", out)
        self.assertIn("lpc gpu stop %s" % r["id"], out)
        self.assertIn("stops itself after 30 min idle", out)
        self.assertEqual(self.fake.deletes(), [])
        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            self.assertEqual(cli.main(["ls"]), 0)
            self.assertEqual(cli.main(["ls", "--json"]), 0)
            self.assertEqual(cli.main(["stop", "--all"]), 0)
            self.assertEqual(cli.main(["ls"]), 0)
        finally:
            sys.stdout = old
        txt = buf.getvalue()
        self.assertIn(r["id"], txt)
        self.assertIn("idle 30m", txt)
        self.assertIn("Stopped %s" % r["id"], txt)
        self.assertTrue(txt.rstrip().endswith("No GPU is running."))
        self.assertEqual(self.fake.instances, {})

    def test_record_survives_a_crash_and_ls_finds_it(self):
        """the CLI dies after the box is up (attach=False stands in for that): a new process finds it in the records"""
        from lp.gpurent import cli, providers
        from lp.machine.vastapi import Vast
        r = self.start(ask=self.answers(""), attach=False)
        self.assertEqual(r["state"], "running")
        providers.reset()
        providers.set_provider("vast", providers.VastRental(api=Vast(base=self.fake.url, key=SECRET)))
        providers.set_provider("pool", self.pool)
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            cli.main(["ls", "--json"])
        finally:
            sys.stdout = old
        rows = json.loads(buf.getvalue())["rentals"]
        self.assertEqual([x["id"] for x in rows], [r["id"]])
        self.assertEqual(rows[0]["state"], "running")

    def test_adopts_a_box_whose_record_lost_its_id(self):
        """crash between the rent call and saving the box id: the label (owner + id) brings it back into the records"""
        from lp.gpurent import cli, providers
        from lp.machine import store
        r = self.start(ask=self.answers(""), attach=False)
        rec = store.load(r["id"])
        iid = rec.pop("provider_id")
        rec["state"] = "creating"
        store.save(rec)
        notes = providers.get("vast").adopt()
        self.assertEqual(len(notes), 1)
        self.assertEqual(store.load(r["id"])["provider_id"], iid)
        self.assertEqual(store.load(r["id"])["state"], "running")
        # someone else's box on the same account (another owner id) is never touched or adopted
        self.fake.instances[1] = {"id": 1, "label": "lpbox-gpu-aaaaaa.o0123456789ab.d%d" % (time.time() + 3600), "dph_total": 0.2}
        self.assertEqual(providers.get("vast").adopt(), [])
        cli.main(["stop", r["id"]])
        self.assertIn(1, self.fake.instances)

    def test_box_that_ended_itself_is_marked_in_ls(self):
        from lp.gpurent import cli
        from lp.machine import store
        r = self.start(ask=self.answers(""), attach=False)
        self.fake.instances.clear()     # lp-guard destroyed it (idle)
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            cli.main(["ls"])
        finally:
            sys.stdout = old
        self.assertIn("No GPU is running.", buf.getvalue())
        self.assertEqual(store.load(r["id"])["state"], "destroyed")

    def test_session_end_when_box_already_gone_says_so_without_asking(self):
        os.environ["FAKE_SSH_MODE"] = "gone"
        ask = self.answers("")
        r = self.start(ask=ask)
        self.assertEqual(len(ask.asked), 1)              # only "Rent it?"
        self.assertIn("The GPU has already stopped", self.out.getvalue())
        self.assertEqual(r["state"], "destroyed")

    def test_declined_rents_nothing(self):
        r = self.start(ask=self.answers("n"))
        self.assertEqual(r["state"], "declined")
        self.assertEqual(self.fake.puts(), [])
        self.assertIn("Nothing rented.", self.out.getvalue())

    def test_no_terminal_needs_yes(self):
        from lp.gpurent import session
        with self.assertRaises(Exception) as e:
            session.start("4090", out=self.out)       # no ask, stdin of a test run is no tty
        self.assertIn("--yes", str(e.exception) + str(getattr(e.exception, "hint", "")))
        self.assertEqual(self.fake.puts(), [])

    def test_agent_needs_owner_opt_in(self):
        os.environ["LP_AGENT"] = "1"
        with self.assertRaises(LpError) as e:
            self.start(ask=self.answers(""))
        self.assertIn("allow_rent", str(e.exception))

    def test_price_cap_names_the_cheapest(self):
        with self.assertRaises(LpError) as e:
            self.start(ask=self.answers(""), max_price=0.2)
        self.assertIn("Cheapest now: RTX 4090 at $0.380/h", str(e.exception))
        self.assertIn("--max-price", str(e.exception))
        self.assertEqual(self.fake.puts(), [])

    def test_any_gpu_takes_the_cheapest(self):
        r = self.start(gpu="any", ask=self.answers("", ""))
        self.assertEqual(self.fake.puts()[0][1], "/asks/14/")
        self.assertEqual(r["gpu"], "RTX 3060")

    def test_taken_offer_moves_on(self):
        self.fake.taken = {13}
        self.start(ask=self.answers("", ""))
        self.assertEqual([c[1] for c in self.fake.puts()], ["/asks/13/", "/asks/11/"])

    def test_idle_stop_off_keeps_the_deadline(self):
        from lp.machine import store
        r = self.start(ask=self.answers(""), idle_minutes=0, hours=2, attach=False)
        self.assertIn("LP_IDLE_SEC=0", self.fake.puts()[0][2]["onstart"])
        self.assertIn("idle auto-stop OFF", self.out.getvalue())
        rec = store.load(r["id"])
        self.assertEqual(rec["idle_minutes"], 120)                     # lp's reaper waits until the deadline too
        self.assertLessEqual(abs(rec["deadline"] - (rec["created"] + 7200)), 2)

    def test_ctrl_c_while_starting_stops_the_box(self):
        from lp.gpurent import providers
        real = providers.VastRental.poll
        n = {"i": 0}

        def poll(self_, rec):
            n["i"] += 1
            if n["i"] == 2:
                raise KeyboardInterrupt()
            return real(self_, rec)
        self.fake.loading_polls = 50
        providers.VastRental.poll = poll
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.start(ask=self.answers(""))
        finally:
            providers.VastRental.poll = real
        self.assertEqual(len(self.fake.deletes()), 1)
        self.assertEqual(self.fake.instances, {})
        self.assertIn("Stopping it (Ctrl-C)", self.out.getvalue())

    def test_missing_guard_stops_the_box(self):
        os.environ["FAKE_SSH_MODE"] = "noguard"
        with self.assertRaises(LpError) as e:
            self.start(ask=self.answers(""))
        self.assertIn("lp-guard", str(e.exception))
        self.assertEqual(self.fake.instances, {})

    def test_ssh_that_never_answers_stops_the_box(self):
        from lp.gpurent import session
        os.environ["FAKE_SSH_MODE"] = "nossh"
        session.SSH_TIMEOUT = 0.2
        with self.assertRaises(LpError) as e:
            self.start(ask=self.answers(""))
        self.assertIn("ssh did not answer", str(e.exception))
        self.assertEqual(self.fake.instances, {})

    def test_spend_guard_daily_cap(self):
        from lp.machine import store
        store.set_config("daily_cap_usd", 1.0, interactive=False)    # tightening needs no terminal
        with self.assertRaises(LpError) as e:
            self.start(ask=self.answers(""), hours=4)               # 0.38 x 4 h = 1.52 > 1.00
        self.assertIn("daily cap", str(e.exception))
        self.assertEqual(self.fake.puts(), [])

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "posix")
    def test_terminal_closed_stops_the_box(self):
        os.environ["FAKE_SSH_MODE"] = "hup"
        r = self.start(ask=self.answers(""))
        self.assertEqual(r["state"], "destroyed")
        self.assertEqual(r["end_reason"], "terminal closed")
        self.assertEqual(self.fake.instances, {})

    def test_zones_refusal_for_a_shared_person(self):
        """inside a workspace, a shared person's lpc gpu asks that lpws; a refusal shows "You can use: ..." and rents nothing"""
        asked = []

        class Z(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers.get("Authorization")))
                ok = "RTX+3060" in self.path
                b = json.dumps({"ok": True} if ok else {"error": "That is not part of what was shared with you. You can use: GPUs (RTX 3060)."}).encode()
                self.send_response(200 if ok else 403)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        z = ThreadingHTTPServer(("127.0.0.1", 0), Z)
        threading.Thread(target=z.serve_forever, daemon=True).start()
        os.environ["LPC_ZONES_URL"] = "http://127.0.0.1:%d" % z.server_address[1]
        os.environ["LPC_ZONES_TOKEN"] = "pair-tok"
        try:
            with self.assertRaises(LpError) as e:
                self.start(ask=self.answers(""))
            self.assertIn("You can use: GPUs (RTX 3060)", str(e.exception))
            self.assertEqual(self.fake.puts(), [])
            self.assertEqual(asked[0], ("/api/zones/check?area=gpu&type=RTX+4090", "Bearer pair-tok"))
            r = self.start(gpu="3060", ask=self.answers("", ""))       # the shared type passes
            self.assertEqual(r["gpu"], "RTX 3060")
            z.shutdown()
            z.server_close()
            with self.assertRaises(LpError) as e:                       # the workspace does not answer: refused
                self.start(gpu="3060", ask=self.answers(""))
            self.assertIn("did not answer", str(e.exception))
        finally:
            os.environ.pop("LPC_ZONES_URL", None)

    def test_open_hands_the_session_to_the_hub(self):
        from lp.gpurent import cli, records
        r = self.start(ask=self.answers(""), open_hub=True)
        p = records.hub_path(r["id"])
        with open(p) as f:
            info = json.load(f)
        self.assertEqual(info["kind"], "gpu-ssh")
        self.assertEqual(info["argv"][-3:], ["ssh", r["id"], "--ask-stop"])
        self.assertEqual(info["argv"][1:3], ["-m", "lp.gpurent"])
        self.assertIn("Terminal tile", self.out.getvalue())
        self.assertEqual(self.ssh_calls()[-1][0], "-T")      # no terminal opened here
        old, sys.stdout = sys.stdout, io.StringIO()
        try:
            cli.main(["stop", r["id"]])
        finally:
            sys.stdout = old
        self.assertFalse(os.path.exists(p))


class TestProviders(Base):
    def test_no_key_no_api_says_how_to_connect(self):
        from lp.gpurent import cli, providers
        providers.reset()
        providers.set_provider("pool", self.pool)
        err = io.StringIO()
        old, sys.stderr = sys.stderr, err
        try:
            code = cli.main(["RTX4090", "--yes"])
        finally:
            sys.stderr = old
        self.assertEqual(code, 5)
        self.assertIn("lpc connect vast", err.getvalue())
        self.assertIn("never printed", err.getvalue())
        self.assertEqual(self.fake.puts(), [])

    def test_pool_lights_up_when_the_api_answers(self):
        from lp.gpurent import providers
        pool = providers.PoolRental(call=FakePool(), signed_in=lambda: True, answers=lambda: False)
        self.assertEqual(pool.ready()[0], False)
        pool = providers.PoolRental(call=FakePool(), signed_in=lambda: True, answers=lambda: True)
        self.assertEqual(pool.ready(), (True, ""))
        offers = pool.offers("4090")
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["dph"], 0.6)          # 60 credits/h

    def test_pool_rent_ssh_stop(self):
        from lp.gpurent import providers
        fp = FakePool()
        providers.reset()
        providers.set_provider("pool", providers.PoolRental(call=fp, signed_in=lambda: True, answers=lambda: True))
        r = self.start(ask=self.answers("", ""), provider="pool")
        self.assertEqual(r["state"], "destroyed")
        self.assertEqual(r["provider"], "pool")
        self.assertIn(("POST", "/launch/gl_abc123/stop", None), fp.calls)
        launch = [c for c in fp.calls if c[1] == "/launch"][0][2]
        self.assertTrue(launch["ssh_key"].startswith("ssh-ed25519 "))
        inter = [c for c in self.ssh_calls() if c[0] == "-t"][0]
        self.assertIn("root@198.51.100.4", inter)

    def test_pool_uses_lpc_account_credentials(self):
        """with lp.lpc.account there (M14a), the pool asks it: route credits -> ready, its api_base + headers carry the calls"""
        import types
        from lp.gpurent import providers
        seen = []
        srv_calls = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                srv_calls.append((self.path, self.headers.get("Authorization")))
                b = json.dumps({"models": [{"gpu": "RTX 4090", "available": 1, "lowest_credits_h": 70}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        class C:
            def __init__(self, route, why=None):
                self.route, self.why = route, why
                self.api_base = "http://127.0.0.1:%d" % srv.server_address[1]

            def headers(self):
                return {"Authorization": "Bearer lpk_test"}
        mod = types.ModuleType("lp.lpc.account")
        state = {"c": C("none", "sign in first: lpc login")}
        mod.credentials = lambda feature="chat", prefer=None: seen.append((feature, prefer)) or state["c"]
        pkg = sys.modules.get("lp.lpc") or types.ModuleType("lp.lpc")
        had_pkg = "lp.lpc" in sys.modules
        old_mod, old_attr = sys.modules.get("lp.lpc.account"), getattr(pkg, "account", None)
        sys.modules["lp.lpc"], sys.modules["lp.lpc.account"] = pkg, mod
        pkg.account = mod
        try:
            p = providers.PoolRental()
            self.assertEqual(p.ready(), (False, "sign in first: lpc login"))
            state["c"] = C("credits")
            self.assertEqual(p.ready(), (True, ""))
            self.assertEqual(seen[-1], ("gpu", "credits"))
            self.assertEqual(p.offers("4090")[0]["dph"], 0.7)
            self.assertEqual(srv_calls[-1][0], "/v1/gpu/prices")
        finally:
            # put back exactly what was there: a fake left as lp.lpc.account (the attribute `from lp.lpc import account`
            # reads) broke every later lp.lpc.account test in the same process
            if old_mod is None:
                del sys.modules["lp.lpc.account"]
            else:
                sys.modules["lp.lpc.account"] = old_mod
            if old_attr is None:
                if getattr(pkg, "account", None) is mod:
                    del pkg.account
            else:
                pkg.account = old_attr
            if not had_pkg:
                del sys.modules["lp.lpc"]
            srv.shutdown()
            srv.server_close()

    def test_runpod_without_a_key_says_how_to_connect(self):
        from lp.gpurent import providers
        os.environ.pop("RUNPOD_API_KEY", None)
        ok, why = providers.get("runpod").ready()      # lp/gpuprov/bridge.py (tests/test_gpuprov_bridge.py covers renting)
        self.assertFalse(ok)
        self.assertIn("lpc connect runpod", why)

    def test_unknown_provider(self):
        from lp.gpurent import providers
        with self.assertRaises(LpError):
            providers.get("nope")


class TestLpcRouter(Base):
    """`lpc gpu ...` through lp/lpc/main.py: lpc's exit codes and one JSON object on stdout"""

    def lpc(self, argv, stdin=None):
        from lp.lpc import main as lpcmain
        o, e = io.StringIO(), io.StringIO()
        old = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = o, e
        try:
            rc = lpcmain.main(argv)
        finally:
            sys.stdout, sys.stderr = old
            for k in ("LPC_JSON", "LPC_YES", "LPC_NO_INPUT", "LPC_NO_BROWSER"):
                os.environ.pop(k, None)
        return rc, o.getvalue(), e.getvalue()

    def setUp(self):
        super().setUp()
        try:
            import lp.lpc.main  # noqa: F401
        except ImportError:
            self.skipTest("no lp/lpc router in this tree")

    def test_rent_without_a_terminal_needs_yes(self):
        rc, o, _ = self.lpc(["gpu", "RTX4090", "--json"])
        self.assertEqual(rc, 5)
        self.assertEqual(json.loads(o)["error"]["code"], "needs_confirm")
        self.assertEqual(self.fake.puts(), [])

    def test_agent_runs_a_command_then_it_stops(self):
        rc, o, e = self.lpc(["gpu", "any", "--yes", "--json", "--", "nvidia-smi"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertTrue(d["ok"])
        self.assertEqual(d["gpu"], "RTX 3060")
        self.assertEqual(d["state"], "destroyed")
        self.assertEqual(d["remote_exit_code"], 0)
        self.assertIn("ran:nvidia-smi", d["output"])
        self.assertEqual(self.fake.instances, {})
        self.assertEqual(o.count("\n"), 1)                  # exactly one JSON line on stdout

    def test_json_rent_leaves_it_running_with_the_ssh_line_then_stop(self):
        rc, o, e = self.lpc(["gpu", "RTX4090", "--yes", "--json"])
        self.assertEqual(rc, 0, e)
        d = json.loads(o)
        self.assertEqual(d["state"], "running")
        self.assertIn("root@203.0.113.9", d["ssh"])
        rc, o, _ = self.lpc(["gpu", "ls", "--json"])
        self.assertEqual([r["id"] for r in json.loads(o)["rentals"]], [d["id"]])
        rc, o, _ = self.lpc(["gpu", "stop", d["id"], "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(o)["stopped"][0]["state"], "destroyed")
        self.assertEqual(self.fake.instances, {})

    def test_exit_codes(self):
        from lp.gpurent import providers
        rc, o, _ = self.lpc(["gpu", "stop", "gpu-nope", "--json"])
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (6, "not_found"))
        rc, o, _ = self.lpc(["gpu", "RTX4090", "--yes", "--max-price", "0.1", "--json"])
        self.assertEqual((rc, json.loads(o)["error"]["code"]), (7, "limit"))
        providers.reset()
        providers.set_provider("pool", self.pool)
        rc, o, _ = self.lpc(["gpu", "RTX4090", "--yes", "--json"])
        d = json.loads(o)
        self.assertEqual((rc, d["error"]["code"]), (9, "missing_dependency"))
        self.assertEqual(d["error"]["hint"], "lpc connect vast")

    def test_spec_is_registered(self):
        from lp.lpc import cmd_gpu, spec
        self.assertIn("gpu", spec.registered())
        for x in cmd_gpu.SPEC["exits"]:
            from lp.lpc import out
            self.assertIn(x, out.EXIT)


class TestConnect(Base):
    def test_connect_vast_stores_in_vault_never_prints(self):
        from lp.gpurent import connect
        from lp import vault
        out = io.StringIO()
        old = sys.stdin
        sys.stdin = io.StringIO(SECRET + "\n")
        try:
            connect.connect("vast", out=out)
        finally:
            sys.stdin = old
        self.assertNotIn(SECRET, out.getvalue())
        self.assertIn("Connected vast", out.getvalue())
        self.assertIn("credit $50.00", out.getvalue())
        v = vault.Vault()
        self.assertEqual(v.get("VAST_API_KEY"), SECRET)
        self.assertEqual(v.meta()["VAST_API_KEY"]["hosts"], ["console.vast.ai"])
        self.assertNotIn(SECRET, json.dumps(v.meta()))

    def test_connect_refuses_a_bad_key(self):
        from lp.gpurent import connect
        from lp import vault
        with self.assertRaises(LpError) as e:
            connect.connect("vast", value="x" * 40, out=io.StringIO())
        self.assertIn("did not accept", str(e.exception))
        self.assertNotIn("VAST_API_KEY", vault.Vault().meta())


class TestKeys(Base):
    def test_key_made_once(self):
        from lp.gpurent import keys
        k1, p1 = keys.ensure_key()
        k2, p2 = keys.ensure_key()
        self.assertEqual((k1, p1), (k2, p2))
        self.assertTrue(p1.startswith("ssh-ed25519 "))
        if os.name == "posix":
            self.assertEqual(os.stat(k1).st_mode & 0o077, 0)

    def test_session_shell_keeps_its_prompt(self):
        """an interactive shell prints its prompt on stderr: the session command must not send that to /dev/null
        (seen on the real Vast run: a terminal with no prompt), and runs under a POSIX sh without bash too"""
        from lp.gpurent import keys
        self.assertNotRegex(keys.SESSION_CMD, r"exec (bash|sh) -l[^;]*2>")
        if shutil.which("sh"):
            p = subprocess.run(["sh", "-c", keys.SESSION_CMD.replace("exec bash -l", "exec bash -c 'echo SHELL-OK >&2'")],
                               capture_output=True, text=True, timeout=20, env=dict(os.environ, HOME=self.home))
            if shutil.which("bash"):
                self.assertIn("SHELL-OK", p.stderr)

    def test_real_ssh_accepts_the_options(self):
        """the options parse in the real OpenSSH client (-G prints the config and exits without connecting)"""
        from lp.gpurent import keys
        ssh = shutil.which("ssh")
        if not ssh:
            self.skipTest("no ssh")
        o = keys.opts({"host": "203.0.113.9", "port": 40022, "user": "root"}, "gpu-x")
        p = subprocess.run([ssh, "-G"] + o, capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("port 40022", p.stdout)
        self.assertIn("identitiesonly yes", p.stdout)


class TestOnstart(unittest.TestCase):
    def test_guard_env_is_checked(self):
        from lp.machine.providers import vast
        with self.assertRaises(LpError):
            vast.onstart_script({"id": "x", "deadline": 1}, 60, {"LP_X": "1; rm -rf /"})
        with self.assertRaises(LpError):
            vast.onstart_script({"id": "x", "deadline": 1}, 60, {"PATH": "1"})
        s = vast.onstart_script({"id": "x", "deadline": 1}, 60)
        self.assertIn("LP_MACHINE_ID=x\\n' > /etc/lp-guard.env", s)


@unittest.skipIf(os.name != "posix" or not shutil.which("bash"), "the guard is a bash script")
class TestGuardEndsOnlyLpMachines(unittest.TestCase):
    """lp-guard ends a machine only where lp put /etc/lp-machine (a rented or lp-built box), never a laptop, a server, a CI
    runner or a test host. The end action is a stub here (LP_END_CMD): no test ever reaches kill 1 or poweroff."""

    def run_guard(self, marker):
        from lp.machine import images
        d = tempfile.mkdtemp()
        try:
            stub = os.path.join(d, "stub.sh")
            with open(stub, "w") as f:
                f.write("#!/bin/sh\necho \"$1\" > %s/stub.called\n" % d)
            os.chmod(stub, 0o755)
            mk = os.path.join(d, "lp-machine")
            if marker:
                open(mk, "w").close()
            c = os.path.join(d, "g.env")
            with open(c, "w") as f:      # LP_DRY_RUN=0 on purpose: the marker check is what is tested
                f.write("LP_PROVIDER=vast\nLP_INTERVAL=1\nLP_DEADLINE=1\nLP_DRY_RUN=0\nLP_MACHINE_MARKER=%s\nLP_END_CMD=%s\n" % (mk, stub))
            p = subprocess.run(["bash", images.GUARD], env=dict(os.environ, LP_GUARD_CONF=c, LP_RUN_DIR=os.path.join(d, "run")),
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(d, "run", "guard.log")) as f:
                log = f.read()
            called = os.path.exists(os.path.join(d, "stub.called"))
            return log, called
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_marker_no_end(self):
        log, called = self.run_guard(marker=False)
        self.assertIn("refusing to end", log)
        self.assertFalse(called)

    def test_marker_ends_through_the_stub(self):
        log, called = self.run_guard(marker=True)
        self.assertIn("end via LP_END_CMD", log)
        self.assertTrue(called)

    def test_every_place_that_starts_a_guard_writes_the_marker(self):
        from lp.machine.providers import vast
        self.assertIn("> /etc/lp-machine", vast.onstart_script({"id": "x", "deadline": 1}, 60))
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lp", "machine", "providers")
        for f in ("proxmox.py", "sandbox.py", "own.py"):
            with open(os.path.join(root, f)) as fh:
                self.assertIn("> /etc/lp-machine", fh.read(), f)


@unittest.skipUnless(sys.platform.startswith("linux") and os.path.isdir("/dev/pts"), "the guard runs on Linux boxes")
class TestGuardTty(unittest.TestCase):
    def run_guard(self, conf, timeout=60, pty_writer=False, session=True):
        """session: an open lpc ssh session registers itself as an lp job (keys.SESSION_CMD); this test process stands in"""
        import pty
        from lp.machine import images
        d = tempfile.mkdtemp()
        rd = os.path.join(d, "run")
        os.makedirs(os.path.join(rd, "jobs"))
        if session:
            with open(os.path.join(rd, "jobs", "lpc-ssh-%d.pid" % os.getpid()), "w") as f:
                f.write(str(os.getpid()))
        c = os.path.join(d, "g.env")
        with open(c, "w") as f:
            f.write(conf)
        master, slave = pty.openpty()
        stop = threading.Event()
        seen = []

        def writer():
            while not stop.wait(1):
                os.write(slave, b".")
                try:
                    os.read(master, 100)
                except OSError:
                    pass

        def reader():
            import select
            while not stop.is_set():
                r, _, _ = select.select([master], [], [], 0.5)
                if r:
                    seen.append(os.read(master, 4096))
        th = threading.Thread(target=writer if pty_writer else reader, daemon=True)
        th.start()
        t0 = time.time()
        try:
            p = subprocess.run(["bash", images.GUARD], env=dict(os.environ, LP_GUARD_CONF=c, LP_RUN_DIR=rd), timeout=timeout)
        finally:
            stop.set()
            th.join(5)          # before the fds close: a live thread would read whatever file gets that fd number next
            os.close(slave)
            os.close(master)
        self.assertEqual(p.returncode, 0)
        with open(os.path.join(rd, "END")) as f:
            end = f.read().strip()
        with open(os.path.join(rd, "guard.log")) as f:
            self.guard_log = f.read()
        shutil.rmtree(d, ignore_errors=True)
        return end, time.time() - t0, b"".join(seen)

    BASE = ("LP_PROVIDER=sandbox\nLP_INTERVAL=1\nLP_DRY_RUN=1\nLP_NET_BYTES=999999999999\nLP_CPU_CORES=50\n"
            "LP_MACHINE_MARKER=/nonexistent/lp-machine\nLP_END_CMD=true\n")      # three locks: dry run, no marker, a stub

    def test_typing_keeps_it_until_the_deadline(self):
        end, el, _ = self.run_guard(self.BASE + "LP_TTY_ACTIVE=1\nLP_IDLE_SEC=12\nLP_DEADLINE=%d\n" % (time.time() + 25), pty_writer=True)
        self.assertEqual(end, "deadline")

    def test_idle_terminal_gets_a_warning_then_stops(self):
        end, el, seen = self.run_guard(self.BASE + "LP_TTY_ACTIVE=1\nLP_IDLE_SEC=14\nLP_WARN_SEC=8\nLP_DEADLINE=%d\n" % (time.time() + 50))
        self.assertTrue(end.startswith("idle"), end)
        self.assertLess(el, 42)                                     # its own warning did not count as activity
        self.assertIn(b"this GPU stops in", seen)

    def test_idle_off_only_the_deadline_ends_it(self):
        end, el, _ = self.run_guard(self.BASE + "LP_IDLE_SEC=0\nLP_DEADLINE=%d\n" % (time.time() + 6), session=False)
        self.assertEqual(end, "deadline")


if __name__ == "__main__":
    unittest.main()
