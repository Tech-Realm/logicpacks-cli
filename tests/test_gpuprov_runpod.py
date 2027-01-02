"""lp.gpuprov.runpod against a stateful fake RunPod GraphQL server on 127.0.0.1 (env LP_GPUPROV_RUNPOD_BASE).
No real RunPod call, no rental, no spend. stdlib only."""
import json
import os
import subprocess
import sys
import tempfile
import shutil
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.util import LpError  # noqa: E402
from lp.gpuprov import runpod as R  # noqa: E402

KEY = "rpa_TESTKEY_0123456789abcdefSECRET"  # gitleaks:allow (fake test key)
OWNER = "0123456789ab"

GPU_TYPES = [
    {"id": "NVIDIA GeForce RTX 4090", "displayName": "RTX 4090", "memoryInGb": 24, "secureCloud": True, "communityCloud": True,
     "securePrice": 0.69, "communityPrice": 0.34},
    {"id": "NVIDIA H100 80GB HBM3", "displayName": "H100 SXM", "memoryInGb": 80, "secureCloud": True, "communityCloud": False,
     "securePrice": 2.99, "communityPrice": None},
    {"id": "NVIDIA H100 PCIe", "displayName": "H100 PCIe", "memoryInGb": 80, "secureCloud": True, "communityCloud": True,
     "securePrice": 2.39, "communityPrice": 1.99},
    {"id": "NVIDIA A100 80GB PCIe", "displayName": "A100 PCIe", "memoryInGb": 80, "secureCloud": True, "communityCloud": True,
     "securePrice": 1.64, "communityPrice": 1.19},
    {"id": "NVIDIA RTX A1000", "displayName": "RTX A1000", "memoryInGb": 8, "secureCloud": True, "communityCloud": False,
     "securePrice": 0.12, "communityPrice": 0},
    {"id": "NVIDIA GeForce RTX 3090", "displayName": "RTX 3090", "memoryInGb": 24, "secureCloud": False, "communityCloud": True,
     "securePrice": 0, "communityPrice": 0.22},
]


class FakeRunPod:
    """Pods go CREATED (no runtime) -> RUNNING with runtime -> public 22/tcp port after `boot_polls` pod queries.
    A terminated pod stays listed for `linger` more queries. Knobs: fail_terminate, never_gone, stock_out, echo_key_error."""

    def __init__(self):
        self.pods = {}
        self.log = []
        self.n = 0
        self.boot_polls = 2
        self.linger = 2
        self.fail_terminate = False
        self.never_gone = False
        self.stock_out = False
        self.echo_key_error = False
        self.raw = None             # a callable(query) -> bytes or None: sent as the whole 200 body (odd shapes)
        self.deploy_500 = False     # the pod is created, then the deploy call answers HTTP 500 (a lost answer)
        self.fail_list = False      # the pods list answers HTTP 500
        self.pod_patch = {}         # merged into every pod view (odd desiredStatus, ports ...)
        self.uptime = 0
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                with fake.lock:
                    fake.log.append({"path": self.path, "body": raw, "auth": self.headers.get("Authorization")})
                    if self.path != "/graphql":
                        return self.send(404, {"error": "no"})
                    if self.headers.get("Authorization") != "Bearer " + KEY:
                        return self.send(401, {"error": "unauthorized key " + (self.headers.get("Authorization") or "")})
                    d = json.loads(raw)
                    body = fake.raw(d["query"]) if fake.raw else None
                    if body is not None:
                        return self.send(200, body)
                    out = fake.handle(d["query"], d.get("variables") or {})
                    if isinstance(out, tuple):
                        return self.send(out[0], out[1])
                    self.send(200, out)

            def send(self, code, obj):
                b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def handle(self, q, v):
        if self.echo_key_error:
            return {"errors": [{"message": "bad request near " + KEY}]}
        if "gpuTypes" in q:
            return {"data": {"gpuTypes": GPU_TYPES}}
        if "podFindAndDeployOnDemand" in q:
            if self.stock_out:
                return {"errors": [{"message": "There are no longer any instances available with the requested specifications."}]}
            self.n += 1
            inp = v["input"]
            pid = "pod%04d" % self.n
            self.pods[pid] = {"id": pid, "name": inp["name"], "desiredStatus": "RUNNING", "costPerHr": 0.34, "gpuCount": 1,
                              "input": inp, "polls": 0, "terminated_at": None}
            if self.deploy_500:
                return (500, {"error": "gateway timeout"})
            return {"data": {"podFindAndDeployOnDemand": {"id": pid, "name": inp["name"], "desiredStatus": "RUNNING",
                                                          "imageName": inp["imageName"], "costPerHr": 0.34, "machineId": "m1"}}}
        if "podTerminate" in q:
            pid = v["input"]["podId"]
            if self.fail_terminate:
                return {"errors": [{"message": "internal error terminating"}]}
            p = self.pods.get(pid)
            if not p:
                return {"errors": [{"message": "pod not found"}]}
            p["terminated_at"] = 0
            return {"data": {"podTerminate": None}}
        if "pod(input" in q:
            p = self.pods.get(v["input"]["podId"])
            if not p:
                return {"data": {"pod": None}}
            if p["terminated_at"] is not None and not self.never_gone:
                p["terminated_at"] += 1
                if p["terminated_at"] > self.linger:
                    del self.pods[p["id"]]
                    return {"data": {"pod": None}}
            p["polls"] += 1
            return {"data": {"pod": dict(self.view(p), **self.pod_patch)}}
        if "myself" in q:
            if self.fail_list and "pods" in q:
                return (500, {"error": "list down"})
            return {"data": {"myself": {"id": "user1", "pods": [
                dict({k: p[k] for k in ("id", "name", "desiredStatus", "costPerHr", "gpuCount")},
                     runtime={"uptimeInSeconds": self.uptime} if self.uptime else None)
                for p in self.pods.values()]}}}
        return {"errors": [{"message": "unknown query"}]}

    def view(self, p):
        out = {k: p[k] for k in ("id", "name", "desiredStatus", "costPerHr")}
        if p["polls"] <= 1:
            out["runtime"] = None
        elif p["polls"] <= self.boot_polls:
            out["runtime"] = {"uptimeInSeconds": 3, "ports": [{"ip": "10.0.0.5", "isIpPublic": False, "privatePort": 22,
                                                                "publicPort": 22, "type": "tcp"}]}
        else:
            out["runtime"] = {"uptimeInSeconds": 30, "ports": [
                {"ip": "10.0.0.5", "isIpPublic": False, "privatePort": 22, "publicPort": 22, "type": "tcp"},
                {"ip": "203.0.113.7", "isIpPublic": True, "privatePort": 22, "publicPort": 40122, "type": "tcp"}]}
        return out


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRunPod()
        self.saved = []
        self._env = os.environ.get("LP_GPUPROV_RUNPOD_BASE")
        os.environ["LP_GPUPROV_RUNPOD_BASE"] = self.fake.base
        self.p = self.make()

    def make(self, key=KEY, owner=OWNER, known=(), records=None):
        records = records if records is not None else {}
        return R.RunPodRental(key=lambda: key, owner_id=lambda: owner, known_ids=lambda: set(known),
                              save=lambda rec: self.saved.append(dict(rec)), load=lambda mid: records.get(mid),
                              stop_tries=6, stop_interval=0, clock=lambda: 1_800_000_000)

    def tearDown(self):
        self.fake.close()
        if self._env is None:
            os.environ.pop("LP_GPUPROV_RUNPOD_BASE", None)
        else:
            os.environ["LP_GPUPROV_RUNPOD_BASE"] = self._env

    def assertNoKey(self, *texts):
        for t in texts:
            self.assertNotIn(KEY, str(t))
            self.assertNotIn(KEY[:12], str(t))

    def rent(self, gpu="RTX4090", rec=None):
        offer = self.p.offers(gpu)[0]
        rec = rec or {"id": "gpu-abc123", "deadline": 1_800_003_600}
        self.p.rent(rec, offer, "ssh-ed25519 AAAATESTPUB lpc", {"max_price": 5, "hours": 1})
        return rec, offer


class Names(unittest.TestCase):
    def test_norm(self):
        for s in ("RTX4090", "rtx 4090", "RTX-4090", "NVIDIA GeForce RTX 4090", "4090"):
            self.assertEqual(R.norm_gpu(s), "rtx4090", s)
        self.assertEqual(R.norm_gpu("H100"), "h100")

    def test_ids(self):
        self.assertEqual(R.gpu_ids("rtx 4090", GPU_TYPES), ["NVIDIA GeForce RTX 4090"])
        self.assertEqual(R.gpu_ids("H100", GPU_TYPES), ["NVIDIA H100 80GB HBM3", "NVIDIA H100 PCIe"])
        self.assertEqual(R.gpu_ids("h100 pcie", GPU_TYPES), ["NVIDIA H100 PCIe"])
        self.assertEqual(R.gpu_ids("A100", GPU_TYPES), ["NVIDIA A100 80GB PCIe"])    # not the RTX A1000
        self.assertEqual(R.gpu_ids("A1000", GPU_TYPES), ["NVIDIA RTX A1000"])
        self.assertEqual(len(R.gpu_ids("any", GPU_TYPES)), len(GPU_TYPES))
        self.assertEqual(R.gpu_ids("B200", GPU_TYPES), [])
        ids_only = [{"id": g["id"]} for g in GPU_TYPES]                          # no displayName to lean on
        self.assertEqual(R.gpu_ids("A100", ids_only), ["NVIDIA A100 80GB PCIe"])
        more = [{"id": "NVIDIA L40"}, {"id": "NVIDIA L40S"}, {"id": "NVIDIA GeForce RTX 3090"},
                {"id": "NVIDIA GeForce RTX 3090 Ti"}]
        self.assertEqual(R.gpu_ids("L40", more), ["NVIDIA L40"])
        self.assertEqual(R.gpu_ids("L40S", more), ["NVIDIA L40S"])
        self.assertEqual(R.gpu_ids("3090", more), ["NVIDIA GeForce RTX 3090"])
        self.assertEqual(R.gpu_ids("3090 ti", more), ["NVIDIA GeForce RTX 3090 Ti"])
        self.assertEqual(R.gpu_ids("L4", more + [{"id": "NVIDIA L4"}]), ["NVIDIA L4"])

    def test_shape(self):
        p = R.RunPodRental(key=lambda: None)
        for attr in ("name", "title", "ready", "offers", "rent", "poll", "after_ssh", "stop", "gone", "adopt"):
            self.assertTrue(hasattr(p, attr), attr)
        self.assertEqual(p.name, "runpod")
        self.assertFalse(p.idle_stop)                                            # M5: no idle auto-stop text for RunPod


class Offers(Base):
    def test_sorted_cheapest_first(self):
        rows = self.p.offers("any", disk_gb=30, limit=50)
        self.assertEqual([r["dph"] for r in rows], sorted(r["dph"] for r in rows))
        self.assertEqual(rows[0]["gpu"], "RTX A1000")
        for r in rows:
            for k in ("id", "gpu", "gpus", "dph", "region", "disk_gb", "provider"):
                self.assertIn(k, r)
            self.assertEqual(r["provider"], "runpod")
            self.assertEqual(r["gpus"], 1)
        self.assertNotIn("NVIDIA RTX A1000@COMMUNITY", [r["id"] for r in rows])    # price 0 = not offered
        self.assertNotIn("NVIDIA GeForce RTX 3090@SECURE", [r["id"] for r in rows])  # not in secure cloud

    def test_gpu_filter_and_all_in_price(self):
        rows = self.p.offers("rtx 4090", disk_gb=30)
        self.assertEqual([r["id"] for r in rows], ["NVIDIA GeForce RTX 4090@COMMUNITY", "NVIDIA GeForce RTX 4090@SECURE"])
        self.assertAlmostEqual(rows[0]["dph"], round(0.34 + 30 * 0.10 / 730, 4))
        self.assertEqual(rows[0]["region"], "community cloud")
        h = self.p.offers("H100", limit=10)
        self.assertEqual([r["dph"] for r in h], sorted(r["dph"] for r in h))
        self.assertEqual({r["gpu_type_id"] for r in h}, {"NVIDIA H100 80GB HBM3", "NVIDIA H100 PCIe"})
        self.assertEqual(len(self.p.offers("any", limit=2)), 2)


class Lifecycle(Base):
    def test_rent_loading_running(self):
        rec, offer = self.rent()
        self.assertEqual(rec["provider_id"], "pod0001")
        self.assertEqual(rec["billing_start"], 1_800_000_000)
        self.assertTrue(rec["label"].startswith("lpc-%s-gpu-abc123" % OWNER))
        inp = self.fake.pods["pod0001"]["input"]
        self.assertEqual(inp["gpuTypeId"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(inp["cloudType"], "COMMUNITY")
        self.assertEqual(inp["ports"], "22/tcp")
        self.assertIn({"key": "PUBLIC_KEY", "value": "ssh-ed25519 AAAATESTPUB lpc"}, inp["env"])
        self.assertEqual(self.saved[-1]["provider_id"], "pod0001")
        self.assertIsNone(self.saved[0].get("provider_id"))     # record saved before the deploy call
        states = [self.p.poll(rec) for _ in range(3)]
        self.assertEqual([s["state"] for s in states], ["loading", "loading", "running"])
        self.assertIsNone(states[0]["conn"])
        self.assertIn("public ssh port", states[1]["msg"])
        self.assertEqual(states[2]["conn"], {"host": "203.0.113.7", "port": 40122, "user": "root"})
        for e in self.fake.log:
            self.assertEqual(e["path"], "/graphql")             # key only in the header, never the URL or body
            self.assertNoKey(e["path"], e["body"])
        self.assertNoKey(json.dumps(rec), json.dumps(self.saved))

    def test_stop_waits_until_gone(self):
        rec, _ = self.rent()
        self.fake.linger = 3
        self.p.stop(rec)
        self.assertNotIn("pod0001", self.fake.pods)
        self.assertTrue(self.p.gone(rec))
        self.assertEqual(self.p.poll(rec)["state"], "gone")
        pod_queries = [e for e in self.fake.log if "pod(input" in e["body"]]
        self.assertGreaterEqual(len(pod_queries), 4)            # it kept asking while the pod lingered

    def test_stop_failure_raises(self):
        rec, _ = self.rent()
        self.fake.fail_terminate = True
        with self.assertRaises(LpError) as c:
            self.p.stop(rec)
        self.assertIn("did not stop", str(c.exception))
        self.fake.fail_terminate = False
        self.fake.never_gone = True
        with self.assertRaises(LpError) as c:
            self.p.stop(rec)
        self.assertIn("still runs", str(c.exception))
        self.assertIn("pod0001", self.fake.pods)

    def test_stop_without_id_and_already_gone(self):
        self.p.stop({"id": "gpu-x"})
        self.p.stop({"id": "gpu-x", "provider_id": "pod9999"})   # RunPod: not found, and not listed: fine

    def test_max_price_and_offer_taken(self):
        offer = self.p.offers("H100")[0]
        with self.assertRaises(LpError) as c:
            self.p.rent({"id": "gpu-1"}, offer, "pub", {"max_price": 1.0})
        self.assertIn("nothing was rented", str(c.exception))
        self.assertEqual(c.exception.code, R.EXIT_LIMIT)
        self.fake.stock_out = True
        with self.assertRaises(R.OfferTaken):
            self.p.rent({"id": "gpu-2"}, offer, "pub", {"max_price": 9})
        self.assertEqual(self.fake.pods, {})

    def test_after_ssh_deadline_guard(self):
        rec, _ = self.rent()
        sent = []
        self.p.after_ssh(rec, lambda cmd: sent.append(cmd) or SimpleNamespace(stdout="guard-ok\n", returncode=0))
        self.assertIn("nohup sh /root/.lpc/deadline.sh 3600", sent[0])
        self.assertEqual(rec["guard"], "deadline")
        with self.assertRaises(LpError):
            self.p.after_ssh(rec, lambda cmd: SimpleNamespace(stdout="guard-missing\n", returncode=0))
        self.p.after_ssh({"id": "g", "provider_id": "x"}, lambda cmd: self.fail("no deadline: nothing to start"))

    def test_guard_script_is_valid_sh(self):
        r = subprocess.run(["sh", "-n"], input=R.DEADLINE_GUARD.replace("SECS", "60"), text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class Adopt(Base):
    def test_adopt_finds_orphan(self):
        rec, _ = self.rent()                                    # known one
        other = self.make(owner="ffffffffffff")
        other.rent({"id": "gpu-other"}, other.offers("rtx4090")[0], "pub", {})    # another computer's pod
        orphan = self.make()
        orphan.rent({"id": "gpu-lost77", "deadline": 1_800_007_200}, orphan.offers("A100")[0], "pub", {})
        self.saved.clear()
        p = self.make(known={rec["provider_id"]})
        notes = p.adopt()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("gpu-lost77", notes[0])
        self.assertEqual(p.adopted[0]["provider_id"], "pod0003")
        self.assertEqual(p.adopted[0]["deadline"], 1_800_007_200)
        self.assertEqual(self.saved[0]["id"], "gpu-lost77")

    def test_adopt_merges_into_existing_record(self):
        orphan = self.make()
        orphan.rent({"id": "gpu-lost77", "deadline": 1_800_007_200}, orphan.offers("A100")[0], "pub", {})
        junk = self.make()
        junk.rent({"id": "notgpu-x"}, junk.offers("A100")[0], "pub", {})    # not an lpc gpu record id: left alone
        self.fake.uptime = 900
        old = {"id": "gpu-lost77", "created": 1_799_999_000, "gpu": "A100 PCIe", "image": "pytorch", "max_hours": 2,
               "deadline": 1_800_007_200, "state": "ended", "end_reason": "never rented: timeout", "ended": 1_799_999_100}
        self.saved.clear()
        p = self.make(records={"gpu-lost77": dict(old)})
        notes = p.adopt()
        self.assertEqual(len(notes), 1, notes)
        r = p.adopted[0]
        for k in ("created", "gpu", "image", "max_hours"):
            self.assertEqual(r[k], old[k], k)                   # kept from the record
        self.assertEqual((r["state"], r["ended"], r["end_reason"]), ("running", None, None))
        self.assertEqual(r["billing_start"], 1_800_000_000 - 900)   # real start from RunPod's uptime
        self.assertEqual(r["provider_id"], "pod0001")

    def test_adopt_odd_cost(self):
        orphan = self.make()
        orphan.rent({"id": "gpu-lost78"}, orphan.offers("A100")[0], "pub", {})
        self.fake.pods["pod0001"]["costPerHr"] = "n/a"
        p = self.make()
        self.assertEqual(len(p.adopt()), 1)
        self.assertEqual(p.adopted[0]["dph"], 0)

    def test_adopt_list_failure_is_a_note(self):
        notes = self.make(key="wrong-key").adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("runpod list failed", notes[0])


class OddAnswers(Base):
    """RunPod answers that do not have the documented shape never escape as raw exceptions"""

    def test_odd_bodies_are_lperrors(self):
        for body in (b"[1, 2]", b'"text"', b"null", b"42", b'{"data": [1]}', b'{"data": {"gpuTypes": "x"}}'):
            self.fake.raw = lambda q, b=body: b
            try:
                rows = self.p.offers("any")
                self.assertEqual(rows, [], body)
            except LpError as e:
                self.assertEqual(e.code, R.EXIT_NETWORK, body)

    def test_gpu_type_without_id_is_skipped(self):
        bad = [{"displayName": "no id", "secureCloud": True, "securePrice": 0.1}, "junk",
               {"id": "NVIDIA GeForce RTX 4090", "displayName": "RTX 4090", "secureCloud": True, "securePrice": "abc",
                "communityCloud": True, "communityPrice": 0.3, "memoryInGb": "lots"}]
        self.fake.raw = lambda q: json.dumps({"data": {"gpuTypes": bad}}).encode()
        rows = self.p.offers("any")
        self.assertEqual([r["id"] for r in rows], ["NVIDIA GeForce RTX 4090@COMMUNITY"])
        self.assertIsNone(rows[0]["vram_gb"])

    def test_string_errors_do_not_leak_the_key(self):
        self.fake.raw = lambda q: json.dumps({"errors": "bad key " + KEY}).encode()
        with self.assertRaises(LpError) as c:
            self.p.offers("any")
        self.assertNoKey(str(c.exception))
        self.assertNotIn("; ".join(KEY[:8]), str(c.exception))
        self.assertIn("***", str(c.exception))
        self.fake.raw = lambda q: json.dumps({"errors": [{"message": "near " + KEY[:-3] + "\x1b]0;pwn\x07"}]}).encode()
        with self.assertRaises(LpError) as c:
            self.p.offers("any")
        self.assertNoKey(str(c.exception))
        self.assertNotIn("\x1b", str(c.exception))

    def test_poll_odd_ports_and_escape_codes(self):
        rec, _ = self.rent()
        self.fake.pod_patch = {"desiredStatus": "\x1b]0;pwn\x07X"}
        s = self.p.poll(rec)
        self.assertEqual(s["state"], "loading")
        self.assertNotIn("\x1b", s["msg"])
        self.assertNotIn("\x07", s["msg"])
        self.fake.pod_patch = {"runtime": {"ports": [{"ip": "203.0.113.7", "isIpPublic": True, "privatePort": "22",
                                                       "publicPort": "abc"}, "junk"]}}
        self.assertEqual(self.p.poll(rec)["state"], "loading")
        self.fake.pod_patch = {"runtime": {"ports": "nope"}}
        self.assertEqual(self.p.poll(rec)["state"], "loading")
        self.fake.pod_patch = {"runtime": {"ports": [{"ip": "203.0.113.7; rm -rf /", "isIpPublic": True, "privatePort": 22,
                                                       "publicPort": 40122}]}}
        self.assertIsNone(self.p.poll(rec)["conn"])

    def test_exited_after_ready_is_terminated_before_gone(self):
        rec, _ = self.rent()
        rec["ready_at"] = 1_800_000_100
        self.fake.pod_patch = {"desiredStatus": "EXITED"}
        self.fake.fail_terminate = True
        s = self.p.poll(rec)
        self.assertEqual(s["state"], "loading")                 # still exists, so never "gone"
        self.assertIn("lpc gpu stop", s["msg"])
        self.fake.fail_terminate = False
        s = self.p.poll(rec)
        self.assertEqual(s["state"], "gone")
        self.assertIsNotNone(self.fake.pods["pod0001"]["terminated_at"])
        self.assertTrue(any("podTerminate" in e["body"] for e in self.fake.log))

    def test_stop_when_api_down_gives_advice(self):
        rec, _ = self.rent()
        self.fake.close()
        with self.assertRaises(LpError) as c:
            self.p.stop(rec)
        self.assertIn("lpc gpu stop gpu-abc123 again", str(c.exception))
        self.fake = FakeRunPod()

    def test_deploy_answer_lost_finds_the_pod(self):
        self.fake.deploy_500 = True
        rec, _ = self.rent()
        self.assertEqual(rec["provider_id"], "pod0001")         # found by name, carries on as a normal rent
        self.assertEqual(self.saved[-1]["provider_id"], "pod0001")

    def test_deploy_answer_lost_and_list_down_is_rent_unknown(self):
        self.fake.deploy_500 = True
        self.fake.fail_list = True
        with self.assertRaises(R.RentUnknown) as c:
            self.rent()
        self.assertNotIsInstance(c.exception, R.OfferTaken)
        self.assertIn("MAY bill", str(c.exception))
        self.fake.deploy_500 = False
        self.fake.stock_out = True
        with self.assertRaises(R.OfferTaken):                   # a real "no GPU" answer stays OfferTaken
            self.rent(rec={"id": "gpu-2"})


class Keys(Base):
    def test_no_key_says_how(self):
        p = self.make(key=None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("lpc connect runpod", why)
        self.assertIn("RUNPOD_API_KEY", why)
        with self.assertRaises(LpError) as c:
            p.offers("rtx4090")
        self.assertEqual(c.exception.code, R.EXIT_NO_KEY)
        self.assertEqual(self.fake.log, [])                     # nothing was sent without a key
        self.assertEqual(self.make().ready(), (True, ""))

    def test_key_never_in_errors(self):
        with self.assertRaises(LpError) as c:
            self.make(key="rpa_WRONG_" + KEY).offers("any")     # the fake echoes the header back in its 401
        self.assertIn("refused the key", str(c.exception))
        self.assertNoKey(str(c.exception))
        self.fake.echo_key_error = True
        with self.assertRaises(LpError) as c:
            self.p.offers("any")
        self.assertIn("***", str(c.exception))
        self.assertNoKey(str(c.exception))

    def test_api_down(self):
        self.fake.close()
        with self.assertRaises(LpError) as c:
            self.p.offers("any")
        self.assertIn("does not answer", str(c.exception))
        self.fake = FakeRunPod()                                # tearDown closes it


class CommandE2E(Base):
    """runs the real module command in a subprocess against the fake server"""

    def run_cmd(self, *args, key=KEY):
        env = dict(os.environ, LP_GPUPROV_RUNPOD_BASE=self.fake.base, PYTHONPATH=ROOT, LP_HOME=self.home)
        env.pop("RUNPOD_API_KEY", None)
        if key:
            env["RUNPOD_API_KEY"] = key
        return subprocess.run([sys.executable, "-m", "lp.gpuprov.runpod"] + list(args), env=env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)

    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="lpc-gpuprov-")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)
        super().tearDown()

    def test_offers_json(self):
        r = self.run_cmd("offers", "rtx 4090", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual([o["id"] for o in d["offers"]], ["NVIDIA GeForce RTX 4090@COMMUNITY", "NVIDIA GeForce RTX 4090@SECURE"])
        self.assertNoKey(r.stdout, r.stderr)
        r = self.run_cmd("offers", "H100")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("H100 PCIe@COMMUNITY", r.stdout.splitlines()[0])
        self.assertEqual(self.fake.pods, {})                    # the command never rents

    def test_ready_and_errors(self):
        r = self.run_cmd("ready", "--json", key=None)
        self.assertEqual(r.returncode, 9)
        self.assertFalse(json.loads(r.stdout)["ready"])
        self.assertIn("lpc connect runpod", r.stdout)
        r = self.run_cmd("ready", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["ready"]), (0, True))
        r = self.run_cmd("offers", "any", key="rpa_BAD_" + KEY)
        self.assertEqual(r.returncode, 13)
        self.assertIn("refused the key", r.stderr)
        self.assertNoKey(r.stdout, r.stderr)
        r = self.run_cmd("ready", "--json", key="rpa_BAD_" + KEY)        # ready asks RunPod: a wrong key is not ready
        self.assertEqual(r.returncode, 13)
        self.assertFalse(json.loads(r.stdout)["ready"])
        self.assertNoKey(r.stdout, r.stderr)
        r = self.run_cmd("ready", "--offline", "--json", key="rpa_BAD_" + KEY)
        self.assertEqual((r.returncode, json.loads(r.stdout)["checked"]), (0, False))
        r = self.run_cmd("bogus", "--json")                               # usage error: exit 2, still one JSON object
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["code"], 2)
        r = self.run_cmd("offers", "--limit", "x")
        self.assertEqual(r.returncode, 2)
        self.fake.raw = lambda q: b"[1, 2]"                               # odd body: JSON error, not a traceback
        r = self.run_cmd("offers", "any", "--json")
        self.assertEqual(r.returncode, 12)
        self.assertEqual(json.loads(r.stdout)["code"], 12)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
