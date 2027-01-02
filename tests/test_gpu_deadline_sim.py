"""Simulated check of the lpc gpu deadline / max-cost guard, with no real rental and no money spent.

Every test runs the REAL command (`python -m lp.lpc.main gpu ...`, the same router the `lpc` console script calls) in a
subprocess, against:
  - a fake Vast API (LP_VAST_BASE) that plays lp-guard: it ends a box by itself once the LP_DEADLINE written into that box's
    onstart script has passed, exactly as the guard on a real box does;
  - a fake ssh client (LPC_SSH) that answers the guard check and runs remote commands as "ran:<cmd>";
  - a LogicPacks API that does not answer (LPC_API_BASE / LP_REGISTRY point at a closed local port), as while the API server is down.

What it pins:
  - --hours sets one deadline everywhere: the --json answer, the local record, and LP_DEADLINE on the box;
    the price line promises "at most $price x hours";
  - --max-price / the hard ceilings / the daily cap refuse BEFORE anything is rented (no PUT to Vast), exit 7 (limit) with a hint;
  - --hours 0 / --max-price 0 are usage errors (exit 2) that name lpc's own flags;
  - a box the guard ended at its deadline, noticed hours later (laptop asleep), costs price x hours, not price x (now - start),
    and it no longer counts against today's daily cap;
  - Vast not answering: exit 12 (network), plain words, nothing rented; ls still answers from the local records with one note;
  - the LogicPacks API not answering: the credits pool says so plainly and Vast (own key) still works.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "5e4d33aa" + "q" * 56        # shaped like a Vast key; must never show up in output or files

FAKE_SSH = r'''
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
cmd = sys.argv[-1]
if "guard" in cmd:
    print("guard-ok")
    sys.exit(0)
if cmd == "true":
    sys.exit(0)
print("ran:" + cmd)
'''


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeVast:
    """Vast's REST API as lp/machine/vastapi.py uses it. The guard: an instance whose onstart LP_DEADLINE has passed is gone."""

    def __init__(self, credit=50.0):
        self.credit = credit
        self.instances = {}
        self.calls = []
        self.next_id = 9100
        self.offers = [
            {"id": 21, "gpu_name": "RTX 4090", "dph_total": 0.40, "geolocation": "Texas, US", "reliability2": 0.995, "gpu_ram": 24564},
            {"id": 22, "gpu_name": "RTX 4090", "dph_total": 0.55, "geolocation": "Norway, NO", "reliability2": 0.995, "gpu_ram": 24564},
            {"id": 23, "gpu_name": "H100 SXM", "dph_total": 2.60, "geolocation": "Utah, US", "reliability2": 0.995, "gpu_ram": 81559},
        ]
        self.lock = threading.Lock()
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

            def do_GET(self):
                outer.calls.append(("GET", self.path, None))
                if not self._auth():
                    return self._send(401, {"error": "auth"})
                outer.guard_tick()
                if self.path.startswith("/users/current"):
                    return self._send(200, {"credit": outer.credit})
                if self.path == "/instances/":
                    return self._send(200, {"instances": outer.public()})
                if self.path.startswith("/instances/"):
                    iid = int(self.path.strip("/").split("/")[1])
                    return self._send(200, {"instances": next((i for i in outer.public() if i["id"] == iid), None)})
                self._send(404, {})

            def do_POST(self):
                b = self._body()
                outer.calls.append(("POST", self.path, b))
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
                if not self._auth():
                    return self._send(401, {"error": "auth"})
                oid = int(self.path.strip("/").split("/")[1])
                o = [x for x in outer.offers if x["id"] == oid][0]
                m = re.search(r"LP_DEADLINE=(\d+)", b.get("onstart") or "")
                with outer.lock:
                    iid = outer.next_id
                    outer.next_id += 1
                    outer.instances[iid] = {"id": iid, "label": b["label"], "actual_status": "running", "status_msg": "",
                                            "public_ipaddr": "203.0.113.21", "ports": {"22/tcp": [{"HostPort": "41022"}]},
                                            "gpu_name": o["gpu_name"], "dph_total": o["dph_total"], "start_date": time.time(),
                                            "_deadline": int(m.group(1)) if m else None, "_onstart": b["onstart"]}
                return self._send(200, {"success": True, "new_contract": iid})

            def do_DELETE(self):
                outer.calls.append(("DELETE", self.path, None))
                with outer.lock:
                    outer.instances.pop(int(self.path.strip("/").split("/")[1]), None)
                self._send(200, {"success": True})

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def guard_tick(self):
        """lp-guard on each box: past LP_DEADLINE the box destroys itself"""
        now = time.time()
        with self.lock:
            for iid in [i for i, x in self.instances.items() if x.get("_deadline") and now >= x["_deadline"]]:
                self.instances.pop(iid)
                self.calls.append(("GUARD-END", iid, None))

    def public(self):
        with self.lock:
            return [{k: v for k, v in x.items() if not k.startswith("_")} for x in self.instances.values()]

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class _Hung(Exception):
    """An lpc run past its timeout, with whatever it printed before it was killed."""


class Sim(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="lpc-gpu-deadline-")
        self.fake = FakeVast()
        self.sshlog = os.path.join(self.home, "ssh.log")
        fs = os.path.join(self.home, "fake_ssh.py")
        with open(fs, "w") as f:
            f.write(FAKE_SSH)
        dead = "http://127.0.0.1:%d" % closed_port()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LPC_", "LP_", "VAST_", "LOGICPACKS_", "FAKE_")) and k not in ("PYTHONPATH",)}
        env.update({"LP_HOME": self.home, "HOME": self.home, "PYTHONPATH": ROOT, "PYTHONUNBUFFERED": "1",
                    "LP_MACHINE_NO_REAP": "1", "LP_MASTER_BACKEND": "file", "LPC_GPU_POLL_S": "0.01",
                    "VAST_API_KEY": SECRET, "LP_VAST_BASE": self.fake.url,
                    "LPC_SSH": json.dumps([sys.executable, fs]), "FAKE_SSH_LOG": self.sshlog,
                    "LPC_API_BASE": dead, "LP_REGISTRY": dead, "LP_AI_URL": dead + "/ai", "LP_API": dead,
                    "LPC_NO_BROWSER": "1"})
        self.env = env

    def tearDown(self):
        self.fake.close()
        shutil.rmtree(self.home, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def lpc(self, *args, env=None, timeout=90):
        t0 = time.time()
        try:
            p = subprocess.run([sys.executable, "-m", "lp.lpc.main", "gpu"] + list(args), cwd=ROOT, env=dict(self.env, **(env or {})),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:      # say what it had printed and what the fake saw, not a bare timeout
            def txt(b):
                return (b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or ""))[-1500:]
            raise _Hung("lpc gpu %s: no exit in %d s\n--- stdout\n%s\n--- stderr\n%s\n--- fake vast calls\n%s" % (
                " ".join(args), timeout, txt(e.stdout), txt(e.stderr), [c[:2] for c in self.fake.calls][-20:]))
        self.assertNotIn("Traceback", p.stderr, p.stderr)
        for s in (p.stdout, p.stderr):
            self.assertNotIn(SECRET, s)
        p.secs = time.time() - t0
        return p

    def one_json(self, p):
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, "stdout must be one JSON line:\n%s\nstderr:\n%s" % (p.stdout, p.stderr))
        return json.loads(lines[0])

    def record(self, rid):
        with open(os.path.join(self.home, "machines", "m", rid + ".json")) as f:
            return json.load(f)

    def write_record(self, rec):
        with open(os.path.join(self.home, "machines", "m", rec["id"] + ".json"), "w") as f:
            json.dump(rec, f)

    def in_store(self, fn):
        """fn(lp.machine.store) in this process, reading the same LP_HOME as the command"""
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = self.home
        try:
            from lp.machine import store
            return fn(store)
        finally:
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old

    def no_secret_in_files(self):
        for dp, _, fs in os.walk(self.home):
            for f in fs:
                with open(os.path.join(dp, f), errors="replace") as fh:
                    self.assertNotIn(SECRET, fh.read(), os.path.join(dp, f))

    # ------------------------------------------------------------------ deadline
    def test_hours_is_one_deadline_everywhere_and_the_guard_ends_it(self):
        # windows 3.9 CI once had the 3.6 s rent run past its 90 s timeout (it passes on every other run): one more try
        # from a fresh setUp, with a RETRIED line and what the hung run printed; a rent that hangs again still fails
        try:
            self._hours_one_deadline()
        except _Hung as e:
            sys.stderr.write("\nRETRIED gpu_deadline_sim hours test after a hang: %s\n" % e)
            self.tearDown()
            self.setUp()
            self._hours_one_deadline()

    def _hours_one_deadline(self):
        t0 = int(time.time())
        p = self.lpc("RTX4090", "--provider", "vast", "--yes", "--json", "--hours", "0.001", "--no-idle-stop")   # 3.6 s
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        self.assertTrue(d["ok"])
        for k in ("id", "provider", "provider_id", "gpu", "price_per_hour", "state", "ssh", "stop", "cost_so_far", "deadline",
                  "idle_stop_minutes", "exit_code", "command"):
            self.assertIn(k, d)
        self.assertEqual((d["provider"], d["gpu"], d["price_per_hour"], d["state"]), ("vast", "RTX 4090", 0.40, "running"))
        self.assertIsNone(d["idle_stop_minutes"])
        self.assertIn("root@203.0.113.21", d["ssh"])
        self.assertEqual(d["stop"], "lpc gpu stop %s" % d["id"])
        # one deadline: the answer, the record, and LP_DEADLINE in the box's guard env
        rec = self.record(d["id"])
        self.assertEqual(rec["deadline"], d["deadline"])
        self.assertEqual(rec["deadline"], rec["created"] + 3)          # int(0.001 h * 3600)
        self.assertGreaterEqual(rec["created"], t0)
        onstart = self.fake.puts()[0][2]["onstart"]
        self.assertIn("LP_DEADLINE=%d" % d["deadline"], onstart)
        self.assertIn("LP_IDLE_SEC=0", onstart)
        self.assertIn("at most $0.0", p.stderr)                        # 0.40 x 0.001 h, said before renting
        # wait past the deadline: the guard (fake) ends the box; ls notices and says why
        time.sleep(max(0.0, d["deadline"] - time.time()) + 1.2)
        p = self.lpc("ls", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        ls = self.one_json(p) if p.stdout.count("\n") <= 1 else json.loads(p.stdout)
        self.assertEqual(ls["rentals"], [])
        self.assertTrue(any(d["id"] in n and "ended on its own" in n for n in ls["notes"]), ls["notes"])
        self.assertIn(("GUARD-END", d["provider_id"], None), self.fake.calls)
        self.assertEqual([c for c in self.fake.calls if c[0] == "DELETE"], [])   # lpc did not have to stop it
        rec = self.record(d["id"])
        self.assertEqual(rec["state"], "destroyed")
        self.assertIn("deadline", rec["end_reason"])
        # never more than price x hours
        cost = (rec["ended"] - rec["billing_start"]) / 3600.0 * rec["dph"]
        self.assertLessEqual(cost, 0.40 * 0.001 + 1e-9)
        self.no_secret_in_files()

    def test_box_ended_at_its_deadline_noticed_hours_later_costs_price_times_hours(self):
        """the laptop slept through the deadline: the guard ended the box at 3 h; lpc notices 5 h after the start"""
        p = self.lpc("RTX4090", "--provider", "vast", "--yes", "--json", "--hours", "3")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        rec = self.record(d["id"])
        now = int(time.time())
        start = now - 5 * 3600
        rec.update({"created": start, "billing_start": start, "deadline": start + 3 * 3600})
        self.write_record(rec)
        with self.fake.lock:                                         # the guard already ended it at the deadline
            self.fake.instances[d["provider_id"]]["_deadline"] = start + 3 * 3600
        p = self.lpc("ls", "--all", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = {r["id"]: r for r in json.loads(p.stdout)["rentals"]}
        r = rows[d["id"]]
        self.assertEqual(r["state"], "destroyed")
        self.assertAlmostEqual(r["cost_usd"], 0.40 * 3, places=3)    # not 0.40 x 5 h
        rec = self.record(d["id"])
        self.assertEqual(rec["ended"], start + 3 * 3600)
        self.assertGreaterEqual(rec["noticed_ended"], now)
        # the ledger (what the daily cap adds up) has 3 h of billing, not 5 h
        self.assertAlmostEqual(self.in_store(lambda store: store.cost_of(store.load(d["id"]))), 1.20, places=3)

    def test_a_box_stopped_by_lpc_after_its_deadline_is_charged_in_full(self):
        """the clamp is only for boxes that ended on their own: if Vast still lists it, it really billed until the stop"""
        p = self.lpc("RTX4090", "--provider", "vast", "--yes", "--json", "--hours", "1")
        d = self.one_json(p)
        rec = self.record(d["id"])
        start = int(time.time()) - 2 * 3600
        rec.update({"created": start, "billing_start": start, "deadline": start + 3600})
        self.write_record(rec)
        p = self.lpc("stop", d["id"], "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        s = self.one_json(p)
        self.assertEqual(s["failed"], 0)
        self.assertGreater(s["total_cost"], 0.40 * 1.9)

    # ------------------------------------------------------------------ max cost
    def test_max_price_refuses_before_renting(self):
        p = self.lpc("H100", "--yes", "--json", "--max-price", "2.0")
        self.assertEqual(p.returncode, 7, p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["error"]["code"], "limit")
        self.assertIn("Cheapest now: H100 SXM at $2.60/h", d["error"]["message"])
        self.assertIn("--max-price", d["error"]["hint"])
        self.assertEqual(self.fake.puts(), [])

    def test_hard_ceilings_refuse_before_renting(self):
        p = self.lpc("H100", "--yes", "--json", "--max-price", "5")
        self.assertEqual(p.returncode, 7)
        d = self.one_json(p)
        self.assertIn("hard ceiling $3.00/h", d["error"]["message"])
        self.assertIn("owner", d["error"]["hint"])
        p = self.lpc("RTX4090", "--yes", "--json", "--hours", "13")
        self.assertEqual(p.returncode, 7)
        d = self.one_json(p)
        self.assertIn("--hours 13.0 is above the hard ceiling 12.0 h", d["error"]["message"])
        self.assertNotIn("--max-hours", d["error"]["message"])
        self.assertEqual(self.fake.puts(), [])
        self.assertEqual([c for c in self.fake.calls if c[1] == "/bundles/"], [])     # refused before even asking Vast

    def test_daily_cap_counts_live_boxes_worst_case(self):
        # first box: 0.40 $/h for 12 h; the cap counts what it can still cost today (until its deadline or UTC midnight)
        p = self.lpc("RTX4090", "--yes", "--json", "--hours", "12", "--max-price", "3")
        self.assertEqual(p.returncode, 0, p.stderr)
        used = self.in_store(lambda store: store.spent_today() + store.committed_today())
        if used < 0.05:
            self.skipTest("a few minutes before UTC midnight: the live box counts almost nothing today")
        # an H100 whose worst case alone fits the $20 cap, but not on top of the live box: refused, nothing rented
        hours = round((20.0 - used / 2) / 2.60, 3)
        self.assertLessEqual(hours, 12)
        p = self.lpc("H100", "--yes", "--json", "--hours", str(hours), "--max-price", "3")
        self.assertEqual(p.returncode, 7, p.stderr)
        d = self.one_json(p)
        self.assertIn("daily cap $20.00", d["error"]["message"])
        self.assertIn("--hours", d["error"]["message"])
        self.assertNotIn("--max-hours", d["error"]["message"])
        self.assertIn("--hours", d["error"]["hint"])
        self.assertEqual(len(self.fake.puts()), 1)
        # nothing billing was left behind by the refusal
        ls = json.loads(self.lpc("ls", "--json").stdout)
        self.assertEqual(len(ls["rentals"]), 1)
        # the same H100 for 3 h fits (at most 4.80 + 7.80 = 12.60)
        p = self.lpc("H100", "--yes", "--json", "--hours", "3", "--max-price", "3")
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.lpc("stop", "--all", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.fake.public(), [])

    def test_credit_floor(self):
        self.fake.credit = 6.0          # 6.00 - 0.40 x 4 h = 4.40 < the $5 floor
        p = self.lpc("RTX4090", "--yes", "--json")
        self.assertEqual(p.returncode, 7, p.stderr)
        self.assertIn("floor", self.one_json(p)["error"]["message"])
        self.assertEqual(self.fake.puts(), [])

    def test_zero_or_negative_limits_are_usage_errors(self):
        for args, flag in ((["--hours", "0"], "--hours"), (["--hours", "-1"], "--hours"), (["--max-price", "0"], "--max-price")):
            p = self.lpc("RTX4090", "--yes", "--json", *args)
            self.assertEqual(p.returncode, 2, (args, p.stdout, p.stderr))
            d = self.one_json(p)
            self.assertEqual(d["error"]["code"], "usage")
            self.assertIn(flag + " must be more than 0", d["error"]["message"])
            self.assertNotIn("--max-hours", d["error"]["message"])
        self.assertEqual(self.fake.calls, [])

    def test_command_mode_stops_and_reports_the_final_cost(self):
        p = self.lpc("RTX4090", "--yes", "--json", "--hours", "0.5", "--", "nvidia-smi")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = self.one_json(p)
        self.assertEqual((d["state"], d["remote_exit_code"]), ("destroyed", 0))
        self.assertIn("ran:nvidia-smi", d["output"])
        self.assertIsNone(d["ssh"])
        self.assertLessEqual(d["cost_so_far"], 0.40 * 0.5)
        self.assertEqual(self.fake.public(), [])

    # ------------------------------------------------------------------ APIs down
    def test_vast_down_is_a_network_error_and_nothing_is_rented(self):
        dead = "http://127.0.0.1:%d" % closed_port()
        p = self.lpc("RTX4090", "--provider", "vast", "--yes", "--json", env={"LP_VAST_BASE": dead})
        self.assertEqual(p.returncode, 12, p.stdout + p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["error"]["code"], "network")
        msg = d["error"]["message"]
        self.assertIn("nothing was rented", msg)
        self.assertIn("did not answer", msg)
        self.assertNotIn("urlopen", msg)
        self.assertIn("network", d["error"]["hint"])
        self.assertEqual([f for f in os.listdir(os.path.join(self.home, "machines", "m"))
                          if json.load(open(os.path.join(self.home, "machines", "m", f))).get("state") != "destroyed"]
                         if os.path.isdir(os.path.join(self.home, "machines", "m")) else [], [])
        # prices: same answer
        p = self.lpc("prices", "--json", env={"LP_VAST_BASE": dead})
        self.assertEqual(p.returncode, 12)

    def test_vast_down_ls_answers_from_the_records_with_one_plain_note(self):
        p = self.lpc("RTX4090", "--yes", "--json", "--hours", "2")
        d = self.one_json(p)
        dead = "http://127.0.0.1:%d" % closed_port()
        p = self.lpc("ls", "--json", env={"LP_VAST_BASE": dead})
        self.assertEqual(p.returncode, 0, p.stderr)
        ls = json.loads(p.stdout)
        self.assertEqual([r["id"] for r in ls["rentals"]], [d["id"]])
        self.assertEqual(ls["rentals"][0]["state"], "running")               # not marked ended just because Vast is down
        self.assertEqual(ls["rentals"][0]["deadline"], d["deadline"])
        self.assertEqual(len(ls["notes"]), 1, ls["notes"])
        self.assertIn("Vast.ai did not answer", ls["notes"][0])
        self.assertIn("not checked", ls["notes"][0])
        self.lpc("stop", d["id"], "--json")

    def test_logicpacks_api_down_pool_says_so_and_vast_still_rents(self):
        p = self.lpc("RTX4090", "--provider", "pool", "--yes", "--json", env={"LOGICPACKS_API_KEY": "lp_test_not_a_real_key"})
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        d = self.one_json(p)
        self.assertEqual(d["error"]["code"], "api_unavailable")
        self.assertIn("LogicPacks GPU is not reachable right now", d["error"]["message"])   # OFF-13 wording
        self.assertIn("nothing was rented", d["error"]["message"])
        self.assertIn("lpc connect vast", d["error"]["message"])
        # not signed in at all: says how to sign in, still plain
        p = self.lpc("RTX4090", "--provider", "pool", "--yes", "--json")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)     # not_signed_in (9 is only a missing dependency: lead, OFF-15)
        self.assertEqual(self.one_json(p)["error"]["code"], "not_signed_in")
        self.assertIn("lpc login", self.one_json(p)["error"]["message"])
        self.assertEqual(self.fake.puts(), [])
        self.assertLess(p.secs, 30)
        p = self.lpc("RTX4090", "--yes", "--json", "--", "true", env={"LOGICPACKS_API_KEY": "lp_test_not_a_real_key"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.one_json(p)["provider"], "vast")


if __name__ == "__main__":
    unittest.main()
