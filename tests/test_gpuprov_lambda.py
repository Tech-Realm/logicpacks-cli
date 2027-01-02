"""lp.gpuprov.lambda_cloud against a stateful fake Lambda Cloud API (no real spend, stdlib only).

Covers: spend guard (lp.machine.policy) before any launch, refusal without a save hook, owner+deadline in the box name,
adopt only this computer's boxes, sweep of boxes past their deadline, token GPU matching (A100 80GB), odd answer
shapes and truncated bodies as LambdaError, escape codes scrubbed, https-only base, M5's OfferTaken class,
offers ordering and filters, no-capacity skip (said, not silent), full lifecycle (key -> launch -> booting ->
active -> terminate -> not listed), ssh key reuse by content, capacity race -> OfferTaken, stop timeout raises,
basic auth, adopt of lost lpc-* boxes, and that the key never shows in errors, notes, repr or a real subprocess run.
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lp.gpuprov import lambda_cloud as L  # noqa: E402
from lp.util import LpError  # noqa: E402

KEY = "secret_lpqa_" + "f00dbabe" * 4
OWNER = "0123456789ab"
OTHER = "fedcba987654"
NOW = 1800000000
OPTS = {"max_price": 5.0, "hours": 1}
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly000000000000000000000 lpc@test"


def itype(name, desc, cents, regions, storage=512, gpus=1):
    return {"instance_type": {"name": name, "description": desc, "gpu_description": desc, "price_cents_per_hour": cents,
                              "specs": {"vcpus": 30, "memory_gib": 200, "storage_gib": storage, "gpus": gpus}},
            "regions_with_capacity_available": [{"name": r, "description": r.replace("-", " ")} for r in regions]}


class FakeLambda:
    """One Lambda account: instance types, ssh keys, instances. Boxes boot after `boot_polls` GETs; terminated boxes
    stay listed for `linger` list calls (None = forever, for the stop-timeout test)."""

    def __init__(self):
        self.types = {
            "gpu_1x_a100": itype("gpu_1x_a100", "A100 (40 GB PCIe)", 129, ["us-east-1", "us-west-2"]),
            "gpu_1x_h100_pcie": itype("gpu_1x_h100_pcie", "H100 (80 GB PCIe)", 249, ["us-south-1"]),
            "gpu_1x_a10": itype("gpu_1x_a10", "A10 (24 GB PCIe)", 75, ["us-east-1"]),
            "gpu_8x_h100_sxm5": itype("gpu_8x_h100_sxm5", "H100 (80 GB SXM5)", 2392, [], gpus=8),
            "gpu_1x_a6000": itype("gpu_1x_a6000", "RTX A6000 (48 GB)", 80, ["us-west-1"], storage=20),
        }
        self.keys = []
        self.instances = {}
        self.calls = []
        self.auths = []
        self.boot_polls = 2
        self.linger = 1
        self.no_capacity_on_launch = False
        self.echo_key_error = False
        self.list_body = set()      # paths answered with a JSON list instead of an object
        self.truncate = False       # Content-Length larger than the body (IncompleteRead)
        self.n = 0
        self.lock = threading.Lock()

    def handle(self, h, method):
        path = h.path.split("?")[0]
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n) or b"{}") if n else {}
        auth = h.headers.get("Authorization") or ""
        with self.lock:
            self.calls.append((method, path, body))
            self.auths.append(auth.split(" ")[0])
            ok = auth in ("Bearer " + KEY, "Basic " + base64.b64encode((KEY + ":").encode()).decode())
            if not ok:
                return 401, {"error": {"code": "global/invalid-api-key", "message": "API key was invalid, expired, or deleted."}}
            if self.echo_key_error:   # a misbehaving server that echoes the credential back
                return 500, {"error": {"code": "global/unknown", "message": "internal: header was %s" % auth,
                                       "suggestion": "key %s" % KEY}}
            if path in self.list_body:
                return 200, [1, 2]
            return self.route(method, path, body)

    def route(self, method, path, body):
        if method == "GET" and path == "/api/v1/instance-types":
            return 200, {"data": self.types}
        if method == "GET" and path == "/api/v1/ssh-keys":
            return 200, {"data": list(self.keys)}
        if method == "POST" and path == "/api/v1/ssh-keys":
            if any(k["name"] == body["name"] for k in self.keys):
                return 400, {"error": {"code": "global/invalid-parameters", "message": "name taken"}}
            k = {"id": "k%d" % (len(self.keys) + 1), "name": body["name"], "public_key": body["public_key"]}
            self.keys.append(k)
            return 200, {"data": k}
        if method == "POST" and path == "/api/v1/instance-operations/launch":
            t = self.types.get(body.get("instance_type_name"))
            if not t:
                return 404, {"error": {"code": "global/object-does-not-exist", "message": "no such type"}}
            names = {k["name"] for k in self.keys}
            if not set(body.get("ssh_key_names") or []) <= names or len(body.get("ssh_key_names") or []) != 1:
                return 400, {"error": {"code": "global/invalid-parameters", "message": "bad ssh key"}}
            caps = [r["name"] for r in t["regions_with_capacity_available"]]
            if self.no_capacity_on_launch or body.get("region_name") not in caps:
                return 400, {"error": {"code": "instance-operations/launch/insufficient-capacity",
                                       "message": "Not enough capacity to fulfill launch request."}}
            self.n += 1
            iid = "inst%04d" % self.n
            self.instances[iid] = {"id": iid, "name": body.get("name"), "status": "booting", "ip": None, "polls": 0,
                                   "ssh_key_names": body["ssh_key_names"], "region": {"name": body["region_name"]},
                                   "instance_type": t["instance_type"], "gone_in": None}
            return 200, {"data": {"instance_ids": [iid]}}
        if method == "GET" and path.startswith("/api/v1/instances/"):
            i = self.instances.get(path.rsplit("/", 1)[1])
            if not i:
                return 404, {"error": {"code": "global/object-does-not-exist", "message": "Instance not found"}}
            if i["status"] == "booting":
                i["polls"] += 1
                if i["polls"] >= self.boot_polls:
                    i.update(status="active", ip="203.0.113.%d" % self.n)
            return 200, {"data": self.public(i)}
        if method == "GET" and path == "/api/v1/instances":
            out = []
            for iid in list(self.instances):
                i = self.instances[iid]
                if i["gone_in"] is not None:
                    if i["gone_in"] <= 0:
                        del self.instances[iid]
                        continue
                    i["gone_in"] -= 1
                out.append(self.public(i))
            return 200, {"data": out}
        if method == "POST" and path == "/api/v1/instance-operations/terminate":
            done = []
            for iid in body.get("instance_ids") or []:
                i = self.instances.get(iid)
                if not i:
                    return 404, {"error": {"code": "global/object-does-not-exist", "message": "Instance not found"}}
                i["status"] = "terminating"
                i["gone_in"] = self.linger if self.linger is not None else 10 ** 9
                done.append(self.public(i))
            return 200, {"data": {"terminated_instances": done}}
        return 404, {"error": {"code": "global/not-found", "message": "no route %s %s" % (method, path)}}

    @staticmethod
    def public(i):
        return {k: v for k, v in i.items() if k not in ("polls", "gone_in")}


def serve(fake):
    class H(BaseHTTPRequestHandler):
        def _do(self, method):
            code, d = fake.handle(self, method)
            raw = json.dumps(d).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw) + (50 if fake.truncate else 0)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._do("GET")

        def do_POST(self):
            self._do("POST")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/api/v1" % srv.server_address[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeLambda()
        self.srv, self.base = serve(self.fake)
        self.said = []
        self.saved = []
        self.checks = []
        self.logged = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def prov(self, **kw):
        kw.setdefault("key", lambda: KEY)
        kw.setdefault("base", self.base)
        kw.setdefault("say", self.said.append)
        kw.setdefault("save", lambda r: self.saved.append(dict(r)))
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("policy_check", lambda dph, mp, h: self.checks.append((dph, mp, h)) or {"ok": True})
        kw.setdefault("owner", lambda: OWNER)
        kw.setdefault("now", lambda: NOW)
        kw.setdefault("known_ids", lambda: [])
        kw.setdefault("log", self.logged.append)
        return L.LambdaRental(**kw)

    def assertNoKey(self, *texts):
        b = base64.b64encode((KEY + ":").encode()).decode()
        for t in texts:
            self.assertNotIn(KEY, str(t))
            self.assertNotIn(b, str(t))


class TestReadyAndOffers(Base):
    def test_ready(self):
        self.assertEqual(self.prov().ready(), (True, ""))
        ok, why = self.prov(key=lambda: None).ready()
        self.assertFalse(ok)
        self.assertIn("set LAMBDA_API_KEY", why)
        ok, why = self.prov(key=lambda: None, connect_hint="lpc connect lambda").ready()
        self.assertIn("lpc connect lambda", why)

    def test_default_key_from_env(self):
        old = os.environ.pop("LAMBDA_API_KEY", None)
        try:
            p = L.LambdaRental(base=self.base, say=self.said.append)
            self.assertFalse(p.ready()[0])
            os.environ["LAMBDA_API_KEY"] = KEY
            self.assertTrue(p.ready()[0])
            self.assertEqual(len(p.offers("any", limit=10)), 3)
        finally:
            os.environ.pop("LAMBDA_API_KEY", None)
            if old is not None:
                os.environ["LAMBDA_API_KEY"] = old

    def test_base_from_env(self):
        os.environ["LP_GPUPROV_LAMBDA_BASE"] = self.base
        try:
            p = L.LambdaRental(key=lambda: KEY, say=self.said.append)
        finally:
            os.environ.pop("LP_GPUPROV_LAMBDA_BASE", None)
        self.assertTrue(p.offers("A10"))
        self.assertEqual(L.LambdaRental(key=lambda: KEY)._base, L.DEFAULT_BASE)

    def test_offers_cheapest_first_with_fields(self):
        p = self.prov()
        o = p.offers("any", disk_gb=30, limit=10)
        self.assertEqual([x["id"] for x in o], ["gpu_1x_a10", "gpu_1x_a100", "gpu_1x_h100_pcie"])
        self.assertEqual([x["dph"] for x in o], [0.75, 1.29, 2.49])
        a100 = o[1]
        self.assertEqual(a100["provider"], "lambda")
        self.assertEqual(a100["region"], "us-east-1")
        self.assertEqual(a100["regions"], ["us-east-1", "us-west-2"])
        self.assertEqual(a100["vram_gb"], 40)
        self.assertEqual(a100["disk_gb"], 512)
        self.assertEqual(p.offers("any", limit=2), o[:2])

    def test_gpu_filter_and_disk_filter(self):
        p = self.prov()
        self.assertEqual([x["id"] for x in p.offers("H100")], ["gpu_1x_h100_pcie"])
        self.assertEqual([x["id"] for x in p.offers("nvidia a100")], ["gpu_1x_a100"])
        self.assertEqual(p.offers("RTX4090"), [])
        self.assertEqual([x["id"] for x in p.offers("A10")], ["gpu_1x_a10"])   # A10 is not A100
        # the A6000 type has capacity but only 20 GiB disk: too small for 30, fine for 10
        self.assertEqual(p.offers("A6000", disk_gb=30), [])
        self.assertEqual([x["id"] for x in p.offers("A6000", disk_gb=10)], ["gpu_1x_a6000"])

    def test_no_capacity_skipped_and_said(self):
        p = self.prov()
        o = p.offers("H100 SXM5")
        self.assertEqual(o, [])
        self.assertEqual(len(self.said), 1)
        self.assertIn("no capacity", self.said[0])
        self.assertIn("gpu_8x_h100_sxm5", self.said[0])
        self.assertEqual(p.notes, self.said)
        # a whole sold-out market: nothing offered, every type named
        for t in self.fake.types.values():
            t["regions_with_capacity_available"] = []
        self.said.clear()
        self.assertEqual(p.offers("any"), [])
        self.assertIn("gpu_1x_a100", self.said[0])
        self.assertIn("gpu_1x_a10,", self.said[0])

    def test_no_note_when_all_have_capacity(self):
        p = self.prov()
        p.offers("A100")
        self.assertEqual(self.said, [])
        self.assertEqual(p.notes, [])


class TestLifecycle(Base):
    def test_full_lifecycle(self):
        p = self.prov()
        offer = p.offers("A100")[0]
        rec = {"id": "gpu-abc123"}
        p.rent(rec, offer, PUB, {"hours": 1, "max_price": 2})
        self.assertEqual(self.checks, [(1.29, 2.0, 1.0)])
        self.assertEqual(rec["provider_id"], "inst0001")
        label = "lpc-gpu-abc123.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW)
        self.assertEqual(rec["label"], label)
        self.assertEqual((rec["deadline"], rec["created"], rec["max_hours"], rec["box_guard"]), (NOW + 3600, NOW, 1.0, False))
        self.assertEqual(L.parse_name(label), ("gpu-abc123", OWNER, NOW + 3600, NOW))
        self.assertEqual([e["event"] for e in self.logged], ["rent"])
        self.assertEqual(rec["provider"], "lambda")
        self.assertEqual(rec["dph"], 1.29)
        self.assertEqual(rec["region"], "us-east-1")
        # saved before launch (crash recovery) and after, with the id
        self.assertNotIn("provider_id", self.saved[0])
        self.assertEqual(self.saved[-1]["provider_id"], "inst0001")
        launch = [c for c in self.fake.calls if c[1].endswith("/launch")][0][2]
        self.assertEqual(launch["instance_type_name"], "gpu_1x_a100")
        self.assertEqual(launch["region_name"], "us-east-1")
        self.assertEqual(launch["name"], label)
        self.assertEqual(launch["ssh_key_names"], ["lpc-gpu-abc123"])
        self.assertEqual(self.fake.keys[0]["public_key"], " ".join(PUB.split()[:2]))

        st = p.poll(rec)
        self.assertEqual((st["state"], st["conn"]), ("loading", None))
        self.assertIn("booting", st["msg"])
        st = p.poll(rec)
        self.assertEqual(st["state"], "running")
        self.assertEqual(st["conn"], {"host": "203.0.113.1", "port": 22, "user": "ubuntu"})
        self.assertIsNone(p.after_ssh(rec, lambda cmd: None))
        self.assertFalse(p.gone(rec))

        p.stop(rec)
        self.assertTrue(p.gone(rec))
        self.assertNotIn("inst0001", self.fake.instances)
        self.assertEqual(p.poll(rec)["state"], "gone")
        # a second stop of a box that is already gone is fine
        p.stop(rec)

    def test_poll_states(self):
        p = self.prov()
        p.rent({"id": "gpu-s"}, p.offers("A10")[0], PUB, OPTS)
        i = self.fake.instances["inst0001"]
        for status, want in (("unhealthy", "loading"), ("terminated", "gone"), ("terminating", "gone"),
                             ("preempted", "gone"), ("booting", "loading")):
            i["status"] = status
            i["polls"] = -100
            self.assertEqual(p.poll({"provider_id": "inst0001"})["state"], want, status)
        i.update(status="active", ip=None)
        self.assertEqual(p.poll({"provider_id": "inst0001"})["state"], "loading")

    def test_ssh_key_reused(self):
        p = self.prov()
        offer = p.offers("A10")[0]
        r1, r2 = {"id": "gpu-one"}, {"id": "gpu-two"}
        p.rent(r1, offer, PUB, OPTS)
        p.rent(r2, offer, PUB.rsplit(" ", 1)[0] + " other-comment", OPTS)
        self.assertEqual(len(self.fake.keys), 1)
        self.assertEqual((r1["ssh_key_name"], r2["ssh_key_name"]), ("lpc-gpu-one", "lpc-gpu-one"))
        posts = [c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/ssh-keys")]
        self.assertEqual(len(posts), 1)
        # a key the user registered by hand with the same content is reused under its own name
        self.fake.keys[0]["name"] = "my-laptop"
        r3 = {"id": "gpu-three"}
        p.rent(r3, offer, PUB, OPTS)
        self.assertEqual(r3["ssh_key_name"], "my-laptop")
        self.assertEqual(len(self.fake.keys), 1)

    def test_key_name_taken_by_other_key(self):
        self.fake.keys.append({"id": "k0", "name": "lpc-gpu-x", "public_key": "ssh-ed25519 AAAAdifferent"})
        p = self.prov()
        rec = {"id": "gpu-x"}
        p.rent(rec, p.offers("A10")[0], PUB, OPTS)
        self.assertTrue(rec["ssh_key_name"].startswith("lpc-gpu-x-"))
        self.assertEqual(len(self.fake.keys), 2)

    def test_capacity_race_is_offer_taken(self):
        p = self.prov()
        offer = p.offers("A100")[0]
        self.fake.no_capacity_on_launch = True
        rec = {"id": "gpu-race"}
        with self.assertRaises(L.OfferTaken) as cm:
            p.rent(rec, offer, PUB, OPTS)
        self.assertTrue(cm.exception.offer_taken)
        self.assertIsInstance(cm.exception, LpError)
        self.assertNotIn("provider_id", rec)
        self.assertEqual(self.fake.instances, {})

    def test_stop_waits_until_not_listed(self):
        self.fake.linger = 3
        sleeps = []
        p = self.prov(sleep=sleeps.append)
        rec = {"id": "gpu-w"}
        p.rent(rec, p.offers("A10")[0], PUB, OPTS)
        p.stop(rec)
        self.assertEqual(len(sleeps), 3)
        self.assertNotIn(rec["provider_id"], self.fake.instances)

    def test_stop_timeout_raises(self):
        self.fake.linger = None   # Lambda keeps listing it
        t = [0.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            t[0] += s

        p = self.prov(sleep=sleep, clock=lambda: t[0], stop_timeout=30, stop_step=5)
        rec = {"id": "gpu-stuck"}
        p.rent(rec, p.offers("A10")[0], PUB, OPTS)
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("still listed", str(cm.exception))
        self.assertIn("lpc gpu stop gpu-stuck", str(cm.exception))
        self.assertEqual(len(sleeps), 6)

    def test_stop_terminate_failure_raises(self):
        p = self.prov()
        rec = {"id": "gpu-f"}
        p.rent(rec, p.offers("A10")[0], PUB, OPTS)
        self.fake.echo_key_error = True
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("could not stop", str(cm.exception))
        self.assertNoKey(cm.exception)

    def test_stop_without_provider_id_is_noop(self):
        self.prov().stop({"id": "gpu-never"})
        self.assertEqual(self.fake.calls, [])

    def test_basic_auth(self):
        p = self.prov(auth="basic")
        self.assertTrue(p.offers("A10"))
        self.assertEqual(set(self.fake.auths), {"Basic"})
        self.prov().offers("A10")
        self.assertIn("Bearer", self.fake.auths)
        with self.assertRaises(LpError):
            self.prov(auth="digest")

    def test_adopt_lost_boxes(self):
        p = self.prov()
        p.rent({"id": "gpu-lost"}, p.offers("A10")[0], PUB, OPTS)
        p.rent({"id": "gpu-kept"}, p.offers("A100")[0], PUB, OPTS)
        base = self.fake.instances["inst0001"]
        # another computer on the same key, a legacy/hand-named lpc box and a stranger's box: none adopted
        self.fake.instances["inst0100"] = dict(base, id="inst0100", name="lpc-gpu-theirs.o%s.d%d.c%d" % (OTHER, NOW + 3600, NOW))
        self.fake.instances["inst0101"] = dict(base, id="inst0101", name="lpc-gpu-plain")
        self.fake.instances["inst9999"] = dict(base, id="inst9999", name="someone-else")
        self.saved.clear()
        p2 = self.prov(known_ids=lambda: ["inst0002"])
        notes = p2.adopt()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("gpu-lost", notes[0])
        self.assertEqual([r["id"] for r in p2.adopted], ["gpu-lost"])
        r = self.saved[0]
        self.assertEqual((r["provider"], r["provider_id"], r["dph"]), ("lambda", "inst0001", 0.75))
        self.assertEqual((r["deadline"], r["created"], r["billing_start"], r["max_hours"]), (NOW + 3600, NOW, NOW, 1.0))
        self.assertTrue(r["label"].startswith("lpc-gpu-lost.o" + OWNER))
        # nothing was stopped: every box is inside its deadline
        self.assertFalse([c for c in self.fake.calls if c[1].endswith("/terminate")])
        # terminating boxes are not adopted
        self.fake.instances["inst0001"]["status"] = "terminating"
        self.assertEqual(p2.adopt(), [])

    def test_sweep_stops_boxes_past_deadline(self):
        p = self.prov()
        p.rent({"id": "gpu-mine"}, p.offers("A10")[0], PUB, OPTS)      # deadline NOW+3600
        base = self.fake.instances["inst0001"]
        self.fake.instances["inst0100"] = dict(base, id="inst0100", name="lpc-gpu-theirs.o%s.d%d.c%d" % (OTHER, NOW + 3600, NOW))
        self.fake.instances["inst0101"] = dict(base, id="inst0101", name="lpc-gpu-plain")
        later = [NOW + 3601]
        p2 = self.prov(now=lambda: later[0], known_ids=lambda: ["inst0001"])
        notes = p2.adopt()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("gpu-mine", notes[0])
        self.assertIn("past its deadline", notes[0])
        self.assertEqual(self.fake.instances["inst0001"]["status"], "terminating")
        self.assertEqual(self.fake.instances["inst0100"]["status"], "booting")   # another computer's: grace first
        later[0] = NOW + 3600 + L.DEADLINE_GRACE + 1
        notes = p2.sweep()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("gpu-theirs", notes[0])
        self.assertEqual(self.fake.instances["inst0100"]["status"], "terminating")
        self.assertEqual(self.fake.instances["inst0101"]["status"], "booting")   # not lpc-named with a deadline: never
        self.assertEqual([e["event"] for e in self.logged if e["event"] == "deadline-stop"], ["deadline-stop"] * 2)

    def test_adopt_reports_list_failure(self):
        p = self.prov(key=lambda: "wrong-key")
        notes = p.adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("lambda list failed", notes[0])
        self.assertIn("invalid", notes[0])


class TestRedaction(Base):
    def test_errors_never_carry_the_key(self):
        self.fake.echo_key_error = True
        for auth in ("bearer", "basic"):
            p = self.prov(auth=auth)
            with self.assertRaises(L.LambdaError) as cm:
                p.offers("A10")
            self.assertEqual(cm.exception.http, 500)
            self.assertIn("***", str(cm.exception))
            self.assertNoKey(cm.exception, cm.exception.args)
            notes = p.adopt()
            self.assertNoKey(*notes)

    def test_repr_and_attributes_hold_no_key(self):
        p = self.prov()
        p.offers("any")
        self.assertNoKey(repr(p), *[v for k, v in vars(p).items() if k != "_key"])

    def test_no_key_and_unreachable(self):
        with self.assertRaises(L.LambdaError) as cm:
            self.prov(key=lambda: None).offers("A10")
        self.assertEqual(cm.exception.code, 2)
        p = self.prov(base="http://127.0.0.1:9/api/v1", key=lambda: KEY)
        p.timeout = 2
        with self.assertRaises(L.LambdaError) as cm:
            p.offers("A10")
        self.assertIn("does not answer", str(cm.exception))
        self.assertNoKey(cm.exception)

    def test_end_to_end_subprocess(self):
        """the real module in a fresh interpreter with the real lp.machine spend guard, ledger and owner id under a temp
        LP_HOME; key and base from env: whole rent/poll/stop, then the daily cap refuses a second big rent"""
        script = r'''
import json, sys
from lp.gpuprov.lambda_cloud import LambdaRental
from lp.machine import store
from lp.util import LpError
p = LambdaRental(sleep=lambda s: None, save=store.save)
ok, why = p.ready()
offers = p.offers("any", disk_gb=30, limit=5)
rec = {"id": store.new_id("gpu")}
p.rent(rec, offers[0], sys.argv[1], {"hours": 1, "max_price": 2})
states = [p.poll(rec)["state"] for _ in range(3)]
saved = store.load(rec["id"])
p.stop(rec)
try:
    p.rent({"id": store.new_id("gpu")}, offers[0], sys.argv[1], {"hours": 40, "max_price": 2})
    refused = None
except LpError as e:
    refused = [e.code, str(e)]
print(json.dumps({"ready": ok, "offers": [o["id"] for o in offers], "provider_id": rec["provider_id"],
                  "states": states, "gone": p.gone(rec), "notes": p.notes, "owner": store.owner_id(),
                  "label": rec["label"], "saved_pid": saved.get("provider_id"), "refused": refused}))
'''
        home = tempfile.mkdtemp(prefix="lpc-lambda-e2e-")
        self.addCleanup(shutil.rmtree, home, True)
        env = dict(os.environ, LAMBDA_API_KEY=KEY, LP_GPUPROV_LAMBDA_BASE=self.base, PYTHONPATH=ROOT, LP_HOME=home)
        r = subprocess.run([sys.executable, "-c", script, PUB], env=env, capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ready"])
        self.assertEqual(out["offers"], ["gpu_1x_a10", "gpu_1x_a100", "gpu_1x_h100_pcie"])
        self.assertEqual(out["states"], ["loading", "running", "running"])
        self.assertTrue(out["gone"])
        self.assertEqual(out["saved_pid"], out["provider_id"])
        self.assertTrue(out["label"].startswith("lpc-gpu-") and (".o%s.d" % out["owner"]) in out["label"], out["label"])
        self.assertEqual(out["refused"][0], 4)
        self.assertIn("daily cap", out["refused"][1])
        self.assertEqual(len([c for c in self.fake.calls if c[1].endswith("/launch")]), 1)   # the refused one never launched
        self.assertIn("gpu_8x_h100_sxm5", r.stderr)   # the skipped type is said on stderr
        self.assertNoKey(r.stdout, r.stderr)


class TestMatching(Base):
    def test_gpu_matches_tokens(self):
        m = L.gpu_matches
        self.assertTrue(m("A100", "gpu_8x_a100_80gb_sxm4", "A100 (80 GB SXM4)"))
        self.assertTrue(m("A100 80GB", "gpu_8x_a100_80gb_sxm4"))
        self.assertTrue(m("a100-80gb", "gpu_1x_a100_sxm4", "A100 (80 GB SXM4)"))
        self.assertFalse(m("A100 40GB", "gpu_1x_a100_sxm4", "A100 (80 GB SXM4)"))
        self.assertFalse(m("A10", "gpu_8x_a100_80gb_sxm4", "A100 (80 GB SXM4)"))
        self.assertTrue(m("A10", "gpu_1x_a10", "A10 (24 GB PCIe)"))
        self.assertFalse(m("H100 80GB", "gpu_1x_h100_pcie"))   # the name alone has no 80GB: matches with the description
        self.assertTrue(m("H100 80GB", "gpu_1x_h100_pcie", "H100 (80 GB PCIe)"))
        self.assertTrue(m("RTX4090", "gpu_1x_rtx4090"))
        self.assertTrue(m("RTX4090", "x", "RTX 4090 (24 GB)"))
        self.assertTrue(m("nvidia rtx a6000", "gpu_1x_a6000", "RTX A6000 (48 GB)"))
        self.assertFalse(m("H200", "gpu_1x_gh200", "GH200 (96 GB)"))
        self.assertFalse(m("", "gpu_1x_a10"))

    def test_offers_a100_80gb_and_8x_label(self):
        self.fake.types["gpu_8x_a100_80gb_sxm4"] = itype("gpu_8x_a100_80gb_sxm4", "A100 (80 GB SXM4)", 1432, ["us-east-1"], gpus=8)
        self.fake.types["gpu_8x_a100_80gb_sxm4"]["instance_type"]["description"] = "8x A100 (80 GB SXM4)"
        p = self.prov()
        o = p.offers("A100", limit=10)
        self.assertEqual([x["id"] for x in o], ["gpu_1x_a100", "gpu_8x_a100_80gb_sxm4"])
        self.assertEqual(o[0]["gpu"], "A100 (40 GB PCIe)")
        self.assertEqual(o[1]["gpu"], "8x A100 (80 GB SXM4)")
        self.assertEqual(o[1]["vram_gb"], 80)
        self.assertEqual([x["id"] for x in p.offers("A100 80GB")], ["gpu_8x_a100_80gb_sxm4"])
        self.assertEqual([x["id"] for x in p.offers("H100 80GB")], ["gpu_1x_h100_pcie"])


class TestSpendSafety(Base):
    def test_policy_refusal_rents_nothing(self):
        from lp.machine.policy import SpendRefused

        def refuse(dph, mp, h):
            raise SpendRefused("daily cap $20.00: test")

        p = self.prov(policy_check=refuse)
        rec = {"id": "gpu-cap"}
        with self.assertRaises(SpendRefused) as cm:
            p.rent(rec, p.offers("A10")[0], PUB, OPTS)
        self.assertEqual(cm.exception.code, 4)
        self.assertNotIn("provider_id", rec)
        self.assertEqual(self.saved, [])
        self.assertFalse([c for c in self.fake.calls if c[0] == "POST"])

    def test_default_policy_is_the_real_spend_guard(self):
        home = tempfile.mkdtemp(prefix="lpc-lambda-pol-")
        self.addCleanup(shutil.rmtree, home, True)
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = home
        try:
            p = self.prov(policy_check=None)
            p._policy = L._default_policy
            offer = p.offers("A100")[0]           # 1.29 $/h
            with self.assertRaises(LpError) as cm:
                p.rent({"id": "gpu-over"}, offer, PUB, {"max_price": 1.0, "hours": 1})
            self.assertIn("above --max-price", str(cm.exception))
            with self.assertRaises(LpError) as cm:
                p.rent({"id": "gpu-long"}, offer, PUB, {"max_price": 2.0, "hours": 20})   # 25.8 > $20 cap
            self.assertIn("daily cap", str(cm.exception))
            self.assertEqual(cm.exception.code, 4)
            self.assertFalse([c for c in self.fake.calls if c[0] == "POST"])
            rec = {"id": "gpu-ok"}
            p.rent(rec, offer, PUB, {"max_price": 2.0, "hours": 1})
            self.assertTrue(rec["provider_id"])
        finally:
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old

    def test_no_save_hook_refuses(self):
        p = self.prov(save=None)
        p._save = None
        rec = {"id": "gpu-nosave"}
        with self.assertRaises(LpError) as cm:
            p.rent(rec, {"id": "gpu_1x_a10", "dph": 0.75, "region": "us-east-1"}, PUB, OPTS)
        self.assertIn("save hook", str(cm.exception))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.checks, [])

    def test_missing_opts_refuse(self):
        p = self.prov()
        for opts in ({}, None, {"hours": 1}, {"max_price": 2}):
            with self.assertRaises(LpError):
                p.rent({"id": "gpu-o"}, {"id": "gpu_1x_a10", "dph": 0.75, "region": "us-east-1"}, PUB, opts)
        self.assertEqual(self.fake.calls, [])

    def test_guard_note_and_flag(self):
        self.assertFalse(L.LambdaRental.box_guard)
        t = L.guard_note(15, "21:30", 2)
        self.assertIn("no on-box auto-stop", t)
        self.assertIn("21:30", t)
        self.assertIn("Idle auto-stop (15 min) is not available", t)
        self.assertNotIn("Idle", L.guard_note(0, "21:30", 2))


class TestOfferTakenClass(Base):
    def test_injected_class_is_raised(self):
        class Theirs(LpError):
            pass

        p = self.prov(offer_taken=Theirs)
        offer = p.offers("A100")[0]
        self.fake.no_capacity_on_launch = True
        with self.assertRaises(Theirs) as cm:
            p.rent({"id": "gpu-t"}, offer, PUB, OPTS)
        self.assertIsInstance(cm.exception, L.OfferTaken)
        self.assertTrue(cm.exception.offer_taken)

    def test_m5_class_found_by_import(self):
        import types
        Theirs = type("OfferTaken", (LpError,), {})
        pkg = types.ModuleType("lp.gpurent")
        mod = types.ModuleType("lp.gpurent.providers")
        mod.OfferTaken = Theirs
        pkg.providers = mod
        saved = {k: sys.modules.get(k) for k in ("lp.gpurent", "lp.gpurent.providers")}
        sys.modules["lp.gpurent"], sys.modules["lp.gpurent.providers"] = pkg, mod
        try:
            p = self.prov()
            offer = p.offers("A100")[0]
            self.fake.no_capacity_on_launch = True
            with self.assertRaises(Theirs):
                p.rent({"id": "gpu-m5"}, offer, PUB, OPTS)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_without_m5_plain_class(self):
        if os.path.isdir(os.path.join(ROOT, "lp", "gpurent")):
            self.skipTest("lp.gpurent is here (M5 merged): covered by test_m5_class_found_by_import")
        self.assertIs(L._taken_class(None), L.OfferTaken)


class TestRobustness(Base):
    def test_list_bodies_are_lambda_errors(self):
        p = self.prov()
        p.rent({"id": "gpu-r"}, p.offers("A10")[0], PUB, OPTS)
        for path in ("/api/v1/instance-types", "/api/v1/instances", "/api/v1/instances/inst0001", "/api/v1/ssh-keys"):
            self.fake.list_body = {path}
            if path.endswith("types"):
                self.assertRaises(L.LambdaError, p.offers, "A10")
            elif path.endswith("instances"):
                self.assertRaises(L.LambdaError, p.gone, {"provider_id": "inst0001"})
                notes = p.adopt()
                self.assertEqual(len(notes), 1)
                self.assertIn("lambda list failed", notes[0])
            elif path.endswith("inst0001"):
                self.assertRaises(L.LambdaError, p.poll, {"provider_id": "inst0001"})
            else:
                self.assertRaises(L.LambdaError, p.rent, {"id": "gpu-r2"}, {"id": "gpu_1x_a10", "dph": 0.75,
                                                                              "region": "us-east-1"}, PUB, OPTS)

    def test_odd_shapes_inside_data(self):
        self.fake.types["weird"] = [1, 2]
        self.fake.types["weird2"] = {"instance_type": "x", "regions_with_capacity_available": "us"}
        self.fake.types["weird3"] = {"instance_type": {"name": "gpu_1x_a10b", "gpu_description": "A10",
                                                       "price_cents_per_hour": "abc", "specs": {"gpus": "x"}},
                                     "regions_with_capacity_available": [{"name": "us-east-1"}]}
        p = self.prov()
        self.assertEqual([x["id"] for x in p.offers("A10")], ["gpu_1x_a10"])
        self.assertEqual(len(p.offers("any", limit=0)), 3)

    def test_truncated_body_is_lambda_error(self):
        self.fake.truncate = True
        p = self.prov()
        p.timeout = 3
        with self.assertRaises(L.LambdaError) as cm:
            p.offers("A10")
        self.assertIn("does not answer", str(cm.exception))

    def test_escape_codes_never_reach_the_terminal(self):
        esc = "\x1b]0;pwned\x07\x1b[2J"
        self.fake.types["gpu_1x_a10"]["instance_type"]["gpu_description"] = "A10 %s(24 GB)" % esc
        self.fake.types["gpu_8x_h100_sxm5"]["instance_type"]["name"] = "gpu_8x_h100%s" % esc
        p = self.prov()
        o = p.offers("any", limit=10)
        self.assertNotIn("\x1b", json.dumps(o))
        self.assertTrue(p.notes)
        self.assertNotIn("\x1b", " ".join(p.notes + self.said))
        self.fake.types = {}
        p2 = self.prov(key=lambda: "wrong")
        try:
            p2.offers("A10")
        except L.LambdaError as e:
            self.assertNotIn("\x1b", str(e))

    def test_plain_http_only_for_localhost(self):
        for base in ("http://example.com/api/v1", "ftp://127.0.0.1/x", "http:///nohost"):
            p = self.prov(base=base)
            ok, why = p.ready()
            self.assertFalse(ok, base)
            self.assertIn("https", why)
            with self.assertRaises(L.LambdaError) as cm:
                p.offers("A10")
            self.assertEqual(cm.exception.code, 2)
        self.assertTrue(self.prov(base="https://cloud.lambda.ai/api/v1").ready()[0])
        self.assertTrue(self.prov(base="http://localhost:1/api/v1").ready()[0])

    def test_default_say_without_stderr(self):
        old = sys.stderr
        sys.stderr = None
        try:
            L._default_say("no capacity")     # pythonw: no AttributeError
        finally:
            sys.stderr = old


class TestNoGpurentImport(unittest.TestCase):
    def test_module_top_level_imports(self):
        import ast
        tree = ast.parse(open(os.path.join(ROOT, "lp", "gpuprov", "lambda_cloud.py")).read())
        mods = set()
        for n in tree.body:       # import time: stdlib + lp.util only; lp.machine / lp.gpurent only lazily
            if isinstance(n, ast.Import):
                mods.update(a.name for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                mods.add("." * n.level + (n.module or ""))
        stdlib_or_lp = {"base64", "hashlib", "http.client", "json", "os", "re", "sys", "time", "urllib.error",
                        "urllib.parse", "urllib.request", "..", "..util"}
        self.assertEqual(mods - stdlib_or_lp, set())
        init = open(os.path.join(ROOT, "lp", "gpuprov", "__init__.py")).read()
        self.assertEqual(init, '"""GPU rental adapters beyond Vast, duck-typed to lp.gpurent.providers.RentalProvider (M5 wires them in)."""\n')

    def test_duck_interface(self):
        p = L.LambdaRental(key=lambda: None)
        for a in ("name", "title", "ready", "offers", "rent", "poll", "after_ssh", "stop", "gone", "adopt"):
            self.assertTrue(hasattr(p, a), a)
        self.assertEqual(p.name, "lambda")


if __name__ == "__main__":
    unittest.main()
