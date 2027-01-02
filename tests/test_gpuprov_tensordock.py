"""lp.gpuprov.tensordock against a stateful fake TensorDock v2 REST server on 127.0.0.1 (env LP_GPUPROV_TENSORDOCK_BASE).
No real TensorDock call, no rental, no spend. stdlib only."""
import copy
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.util import LpError  # noqa: E402
from lp.gpuprov import tensordock as T  # noqa: E402

KEY = "tdk_TESTKEY_0123456789abcdefSECRET"  # gitleaks:allow (fake test key)
OWNER = "0123456789ab"


def hostnode(hid, city, country, gpus, per_vcpu, per_ram, per_storage, ports=(20022, 20023), max_storage=2000, uptime=99.5):
    return {"id": hid, "location_id": "loc-" + hid, "engine": "kvm", "uptime_percentage": uptime,
            "location": {"city": city, "stateprovince": "", "country": country},
            "available_resources": {"gpus": [dict(g) for g in gpus], "max_vcpus_per_gpu": 8, "max_ram_per_gpu": 32,
                                    "max_storage_gb": max_storage, "available_ports": list(ports), "has_public_ip_available": False},
            "pricing": {"per_vcpu_hr": per_vcpu, "per_gb_ram_hr": per_ram, "per_gb_storage_hr": per_storage}}


HOSTNODES = [
    # cheap GPU, expensive storage: all-in it is NOT the cheapest 4090
    hostnode("hn-a", "Dallas", "United States", [{"v0Name": "geforcertx4090-pcie-24gb", "displayName": "NVIDIA GeForce RTX 4090 PCIe 24GB",
                                                  "availableCount": 2, "price_per_hr": 0.30}], 0.003, 0.002, 0.0010),
    hostnode("hn-b", "Frankfurt", "Germany", [{"v0Name": "geforcertx4090-pcie-24gb", "displayName": "NVIDIA GeForce RTX 4090 PCIe 24GB",
                                               "availableCount": 1, "price_per_hr": 0.35},
                                              {"v0Name": "h100-sxm5-80gb", "displayName": "NVIDIA H100 SXM5 80GB",
                                               "availableCount": 1, "price_per_hr": 2.25}], 0.003, 0.002, 0.00005),
    hostnode("hn-c", "Tokyo", "Japan", [{"v0Name": "rtxa1000-pcie-8gb", "displayName": "NVIDIA RTX A1000 8GB",
                                         "availableCount": 4, "price_per_hr": 0.08}], 0.002, 0.001, 0.00005),
    # no free port: unusable over ssh, never offered
    hostnode("hn-d", "Oslo", "Norway", [{"v0Name": "geforcertx4090-pcie-24gb", "displayName": "NVIDIA GeForce RTX 4090 PCIe 24GB",
                                         "availableCount": 3, "price_per_hr": 0.10}], 0.001, 0.001, 0.00001, ports=()),
    # sold out
    hostnode("hn-e", "Paris", "France", [{"v0Name": "geforcertx4090-pcie-24gb", "displayName": "NVIDIA GeForce RTX 4090 PCIe 24GB",
                                          "availableCount": 0, "price_per_hr": 0.05}], 0.001, 0.001, 0.00001),
]


class FakeTensorDock:
    """Instances go 'deploying' -> 'running' (no port forward yet) -> running with ip + port forward after `boot_polls` gets.
    A deleted instance stays listed as 'deleting' for `linger` more gets. Knobs: take_on_deploy, fail_delete, never_gone, echo_key."""

    def __init__(self):
        self.lock = threading.Lock()
        self.hostnodes = copy.deepcopy(HOSTNODES)
        self.instances = {}
        self.calls = []
        self.auth_seen = []
        self.paths_seen = []
        self.n = 0
        self.boot_polls = 2
        self.linger = 1
        self.take_on_deploy = set()
        self.fail_delete = False
        self.never_gone = False
        self.echo_key = False

    def handle(self, method, path, body, auth):
        with self.lock:
            self.calls.append((method, path, body))
            self.auth_seen.append(auth)
            self.paths_seen.append(path)
            if auth != "Bearer " + KEY:
                return 401, {"error": "Unauthorized"}
            if self.echo_key:
                return 400, {"error": "bad request for token %s" % KEY}
            if method == "GET" and path == "/hostnodes":
                return 200, {"data": {"hostnodes": self.hostnodes}}
            if method == "POST" and path == "/instances":
                return self.deploy(body)
            if method == "GET" and path == "/instances":
                return 200, {"data": [self.view(i) for i in self.instances.values()]}
            if path.startswith("/instances/"):
                iid = path.split("/")[2]
                inst = self.instances.get(iid)
                if method == "GET":
                    if not inst:
                        return 404, {"error": "Instance not found"}
                    return 200, self.tick(inst)
                if method == "DELETE":
                    if self.fail_delete:
                        return 500, {"error": "internal error"}
                    if not inst:
                        return 404, {"error": "Instance not found"}
                    inst["status"] = "deleting"
                    inst["left"] = self.linger
                    return 200, {"status": "success"}
            return 404, {"error": "no route"}

    def deploy(self, body):
        a = body["data"]["attributes"]
        hn = next((h for h in self.hostnodes if h["id"] == a.get("hostnode_id")), None)
        if not hn:
            return 404, {"error": "hostnode not found"}
        (model, want), = a["resources"]["gpus"].items()
        g = next((x for x in hn["available_resources"]["gpus"] if x["v0Name"] == model), None)
        if hn["id"] in self.take_on_deploy or not g or g["availableCount"] < want["count"]:
            return 400, {"error": "Not enough GPUs available on this hostnode"}
        pf = a["port_forwards"][0]
        ports = hn["available_resources"]["available_ports"]
        if pf["internal_port"] != 22 or pf["external_port"] not in ports:
            return 400, {"error": "Requested port is already in use"}
        assert a["ssh_key"].startswith("ssh-ed25519 ")
        assert a["resources"]["storage_gb"] >= 100
        g["availableCount"] -= want["count"]
        ports.remove(pf["external_port"])
        self.n += 1
        iid = "td-%04d" % self.n
        self.instances[iid] = {"id": iid, "name": a["name"], "status": "deploying", "gets": 0, "hostnode": hn["id"],
                               "port": pf["external_port"], "rate": 0.5, "body": a}
        return 200, {"data": {"type": "virtualmachine", "id": iid, "name": a["name"], "status": "deploying"}}

    def view(self, inst):
        v = {"type": "virtualmachine", "id": inst["id"], "name": inst["name"], "status": inst["status"], "rateHourly": inst["rate"]}
        if inst["status"] == "running" and inst["gets"] > self.boot_polls:
            v["ipAddress"] = "203.0.113.%d" % (10 + int(inst["id"][-2:]))
            v["portForwards"] = [{"internal_port": 22, "external_port": inst["port"]}]
        return v

    def tick(self, inst):
        inst["gets"] += 1
        if inst["status"] == "deploying" and inst["gets"] >= 1:
            inst["status"] = "running"
        elif inst["status"] == "deleting" and not self.never_gone:
            if inst["left"] <= 0:
                del self.instances[inst["id"]]
                return {"id": inst["id"], "status": "deleted"}
            inst["left"] -= 1
        return self.view(inst)


def serve(fake):
    class H(BaseHTTPRequestHandler):
        def _go(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"null") if n else None
            path = self.path
            assert path.startswith("/api/v2"), path
            code, d = fake.handle(method, path[len("/api/v2"):], body, self.headers.get("Authorization"))
            raw = json.dumps(d).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def do_DELETE(self):
            self._go("DELETE")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d/api/v2" % srv.server_address[1]


PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY lpc"


class TensorDockTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeTensorDock()
        self.srv, self.base = serve(self.fake)
        self.saved = []
        self.known = set()
        self.p = self.make()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def make(self, key=KEY, **kw):
        return T.TensorDockRental(key=lambda: key, base=self.base, owner_id=lambda: OWNER, known_ids=lambda: self.known,
                                  save=lambda r: self.saved.append(dict(r)), load=self.no_record, stop_interval=0, clock=lambda: 1_800_000_000, **kw)

    @staticmethod
    def no_record(mid):
        raise LpError("no machine %s" % mid)

    def rec(self, rid="gpu-abc123"):
        return {"id": rid, "lpc": True, "provider": "tensordock", "deadline": 1_800_003_600}

    # -------------------------------------------------------- offers
    def test_offers_all_in_price_includes_storage_cheapest_first(self):
        offs = self.p.offers("RTX4090", disk_gb=100, limit=10)
        self.assertEqual([o["hostnode_id"] for o in offs], ["hn-b", "hn-a"])   # hn-d has no port, hn-e is sold out
        b, a = offs
        # 4 vCPU, 16 GB RAM, 100 GB disk
        self.assertAlmostEqual(b["dph"], round(0.35 + 4 * 0.003 + 16 * 0.002 + 100 * 0.00005, 4))
        self.assertAlmostEqual(a["dph"], round(0.30 + 4 * 0.003 + 16 * 0.002 + 100 * 0.0010, 4))
        self.assertLess(a["gpu_dph"], b["gpu_dph"])       # a has the cheaper GPU ...
        self.assertLess(b["dph"], a["dph"])               # ... but storage makes b cheaper all-in
        self.assertEqual(b["id"], "geforcertx4090-pcie-24gb@hn-b")
        self.assertEqual(b["provider"], "tensordock")
        self.assertEqual(b["vram_gb"], 24)
        self.assertEqual(b["where"], "Frankfurt, Germany")
        self.assertEqual(b["ports"], [20022, 20023])

    def test_offers_storage_scales_and_minimum_disk(self):
        small = self.p.offers("4090", disk_gb=30)[0]
        self.assertEqual(small["disk_gb"], T.MIN_DISK_GB)
        big = [o for o in self.p.offers("4090", disk_gb=1000, limit=10) if o["hostnode_id"] == "hn-a"][0]
        self.assertAlmostEqual(big["dph"], round(0.30 + 4 * 0.003 + 16 * 0.002 + 1000 * 0.0010, 4))
        self.assertEqual(self.p.offers("4090", disk_gb=5000), [])     # more than any hostnode has

    def test_gpu_matching(self):
        self.assertEqual([o["gpu_model"] for o in self.p.offers("H100")], ["h100-sxm5-80gb"])
        self.assertEqual(self.p.offers("A100"), [])                    # A100 must not match the RTX A1000
        self.assertEqual([o["gpu_model"] for o in self.p.offers("A1000")], ["rtxa1000-pcie-8gb"])
        anyo = self.p.offers("any", limit=0)
        self.assertEqual(len(anyo), 4)
        self.assertEqual(anyo[0]["gpu_model"], "rtxa1000-pcie-8gb")
        self.assertEqual([o["dph"] for o in anyo], sorted(o["dph"] for o in anyo))
        self.assertEqual(len(self.p.offers("any", limit=2)), 2)

    # -------------------------------------------------------- lifecycle
    def test_lifecycle_rent_poll_ssh_stop(self):
        offer = self.p.offers("RTX4090")[0]
        rec = self.rec()
        self.p.rent(rec, offer, PUB, {"max_price": 1.0, "hours": 1})
        self.assertEqual(rec["provider_id"], "td-0001")
        self.assertEqual(rec["label"], "lpc-%s-gpu-abc123-d1800003600" % OWNER)
        self.assertEqual(rec["dph"], offer["dph"])
        self.assertTrue(self.saved[0].get("label") and not self.saved[0].get("provider_id"))   # saved before the deploy call
        self.assertEqual(self.saved[-1]["provider_id"], "td-0001")
        body = self.fake.instances["td-0001"]["body"]
        self.assertEqual(body["hostnode_id"], "hn-b")
        self.assertEqual(body["port_forwards"], [{"internal_port": 22, "external_port": 20022}])
        self.assertEqual(body["ssh_key"], PUB)
        self.assertEqual(body["resources"]["gpus"], {"geforcertx4090-pcie-24gb": {"count": 1}})
        states = []
        for _ in range(6):
            r = self.p.poll(rec)
            states.append(r["state"])
            if r["state"] == "running":
                break
        self.assertEqual(states[0], "loading")
        self.assertEqual(r["state"], "running")
        self.assertEqual(r["conn"], {"host": "203.0.113.11", "port": 20022, "user": "user"})   # mapped port, not 22
        ran = []
        self.p.after_ssh(rec, lambda cmd: ran.append(cmd) or SimpleNamespace(stdout="guard-ok\n", returncode=0))
        self.assertIn("sleep", ran[0])
        self.assertIn(" 3600 ", ran[0])
        self.assertEqual(rec["guard"], "deadline-poweroff")
        with self.assertRaises(LpError):
            self.p.after_ssh(rec, lambda cmd: SimpleNamespace(stdout="guard-missing\n", returncode=0))
        self.assertFalse(self.p.gone(rec))
        self.p.stop(rec)                         # returns only once it is no longer listed
        self.assertNotIn("td-0001", self.fake.instances)
        self.assertTrue(self.p.gone(rec))
        self.assertEqual(self.p.poll(rec)["state"], "gone")
        self.p.stop(rec)                         # a second stop of a gone VM is fine
        self.assertTrue(all(a == "Bearer " + KEY for a in self.fake.auth_seen))
        self.assertFalse(any(KEY in p for p in self.fake.paths_seen))

    def test_max_price_refuses_without_renting(self):
        offer = self.p.offers("H100")[0]
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec(), offer, PUB, {"max_price": 0.5})
        self.assertNotIsInstance(cm.exception, T.OfferTaken)
        self.assertEqual(self.fake.instances, {})

    def test_offer_taken_between_search_and_rent(self):
        offs = self.p.offers("RTX4090")
        self.assertTrue(issubclass(T.OfferTaken, LpError))
        # someone else takes hn-b's only 4090 after our search
        self.fake.hostnodes[1]["available_resources"]["gpus"][0]["availableCount"] = 0
        rec = self.rec()
        with self.assertRaises(T.OfferTaken):
            self.p.rent(rec, offs[0], PUB, {"hours": 1})
        self.assertNotIn("provider_id", rec)
        self.p.rent(rec, offs[1], PUB, {"hours": 1})     # the caller tries the next one
        self.assertEqual(rec["provider_id"], "td-0001")
        self.assertEqual(self.fake.instances["td-0001"]["hostnode"], "hn-a")

    def test_port_taken_is_offer_taken(self):
        off = self.p.offers("H100")[0]
        self.fake.hostnodes[1]["available_resources"]["available_ports"].remove(20022)
        with self.assertRaises(T.OfferTaken):
            self.p.rent(self.rec(), off, PUB, {})

    def test_server_error_is_not_offer_taken(self):
        off = self.p.offers("H100")[0]
        self.fake.take_on_deploy = set()
        orig = self.fake.deploy
        self.fake.deploy = lambda body: (503, {"error": "Service Unavailable"})
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec(), off, PUB, {})
        self.assertNotIsInstance(cm.exception, T.OfferTaken)
        self.fake.deploy = orig

    def test_stop_raises_when_still_listed(self):
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        self.fake.never_gone = True
        p = self.make(stop_tries=3)
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("still listed", str(cm.exception))
        self.fake.fail_delete = True
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("did not delete", str(cm.exception))

    def test_powered_off_after_ready_is_gone_in_poll_but_still_needs_stop(self):
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        self.fake.instances[rec["provider_id"]]["status"] = "stopped"
        self.assertEqual(self.p.poll(rec)["state"], "loading")
        rec["ready_at"] = 1
        self.assertEqual(self.p.poll(rec)["state"], "gone")
        self.assertFalse(self.p.gone(rec))   # still listed (storage bills): stop must delete it
        self.p.stop(rec)
        self.assertTrue(self.p.gone(rec))

    def test_adopt_finds_lost_vms_of_this_computer_only(self):
        rec = self.rec("gpu-lost01")
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        other = self.rec("gpu-other1")
        p2 = T.TensorDockRental(key=lambda: KEY, base=self.base, owner_id=lambda: "ffffffffffff", known_ids=lambda: set(),
                                save=lambda r: None)
        p2.rent(other, self.p.offers("4090")[0], PUB, {})
        known = self.make()
        self.known = {rec["provider_id"]}
        self.assertEqual(known.adopt(), [])
        self.known = set()
        self.saved.clear()
        notes = self.make().adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("gpu-lost01", notes[0])
        self.assertEqual(self.saved[0]["provider_id"], rec["provider_id"])
        self.assertEqual(self.saved[0]["deadline"], 1_800_003_600)
        self.assertEqual(self.saved[0]["provider"], "tensordock")

    def test_adopt_merges_into_the_record_saved_before_the_post(self):
        # crash between POST and the second save: the record exists without provider_id
        store = {"gpu-aa11": {"id": "gpu-aa11", "image": "lpc-gpu", "lpc": True, "provider": "tensordock", "billing_start": 1000,
                              "max_hours": 2, "created": 900, "gpu": "RTX 4090", "dph": 0.42,
                              "label": "lpc-%s-gpu-aa11-d1800003600" % OWNER}}

        def load(mid):
            if mid not in store:
                raise LpError("no machine %s" % mid)
            return store[mid]

        def save(r):
            store[r["id"]] = dict(r)
        listed = [{"id": "vm1", "name": "lpc-%s-gpu-aa11-d1800003600" % OWNER, "status": "running"},     # no rateHourly
                  {"id": "vm2", "name": "lpc-%s-notgpu-x" % OWNER, "status": "running"},                # not an lpc gpu id
                  {"name": "lpc-%s-gpu-noid" % OWNER, "status": "running"}]                            # no id: skipped
        p = T.TensorDockRental(key=lambda: KEY, base=self.base, owner_id=lambda: OWNER, known_ids=lambda: set(),
                               save=save, load=load, clock=lambda: 1_800_000_000)
        p._instances = lambda: listed
        notes = p.adopt()
        self.assertEqual(len(notes), 1)
        r = store["gpu-aa11"]
        self.assertEqual((r["billing_start"], r["dph"], r["image"], r["max_hours"], r["created"], r["gpu"]),
                         (1000, 0.42, "lpc-gpu", 2, 900, "RTX 4090"))
        self.assertEqual((r["provider_id"], r["state"]), ("vm1", "running"))
        self.assertNotIn("notgpu-x", store)
        # no record at all: a new one, billing from now, a zero rate flagged unknown (never read as free)
        store.clear()
        p.adopt()
        r = store["gpu-aa11"]
        self.assertEqual((r["billing_start"], r["deadline"], r["max_hours"]), (1_800_000_000, 1_800_003_600, 1.0))
        self.assertTrue(r["dph_unknown"])

    def test_post_ok_with_unknown_shape_is_never_offer_taken(self):
        off = self.p.offers("H100")[0]
        orig = self.fake.deploy

        def odd(body):
            code, d = orig(body)
            return code, {"data": {"instance": {"id": d["data"]["id"]}}}
        self.fake.deploy = odd
        rec = self.rec()
        self.p.rent(rec, off, PUB, {})          # nested shape is understood
        self.assertEqual(rec["provider_id"], "td-0001")

        def found_by_name(body):
            orig(body)
            return 200, {"status": "success"}
        self.fake.deploy = found_by_name
        rec2 = self.rec("gpu-second")
        self.p.rent(rec2, self.p.offers("4090")[0], PUB, {})     # no id at all: looked up by its name
        self.assertEqual(rec2["provider_id"], "td-0002")
        self.fake.deploy = lambda body: (200, {"status": "success"})
        rec3 = self.rec("gpu-third")
        with self.assertRaises(LpError) as cm:
            self.p.rent(rec3, self.p.offers("4090")[0], PUB, {})
        self.assertNotIsInstance(cm.exception, T.OfferTaken)
        self.assertIsInstance(cm.exception, T.MaybeRented)
        self.assertIn("may exist", str(cm.exception))
        self.assertTrue(self.saved[-1].get("label"))    # the label stays saved so adopt can find the VM

    def test_post_timeout_finds_the_vm_by_name(self):
        off = self.p.offers("H100")[0]
        orig_call = self.p.call

        def call(method, path, body=None):
            r = orig_call(method, path, body)
            if method == "POST":
                raise LpError("TensorDock does not answer (timed out)", code=4)
            return r
        self.p.call = call
        rec = self.rec()
        self.p.rent(rec, off, PUB, {})
        self.assertEqual(rec["provider_id"], "td-0001")
        self.p.call = lambda m, path, body=None: (_ for _ in ()).throw(LpError("TensorDock does not answer (refused)", code=4))
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec("gpu-y"), off, PUB, {})
        self.assertNotIsInstance(cm.exception, T.OfferTaken)

    def test_account_problems_are_not_offer_taken(self):
        off = self.p.offers("H100")[0]
        for code, msg in ((402, "Insufficient balance"), (400, "insufficient funds in your account")):
            self.fake.deploy = lambda body, c=code, m=msg: (c, {"error": m})
            with self.assertRaises(LpError) as cm:
                self.p.rent(self.rec(), off, PUB, {})
            self.assertNotIsInstance(cm.exception, T.OfferTaken)
            self.assertIn("balance", str(cm.exception))
        self.fake.deploy = lambda body: (400, {"error": "Insufficient GPUs available"})
        with self.assertRaises(T.OfferTaken):
            self.p.rent(self.rec(), off, PUB, {})

    def test_offers_skip_bad_hostnodes_and_ports(self):
        good = copy.deepcopy(self.fake.hostnodes[0])
        noid = copy.deepcopy(good)
        del noid["id"]
        noid["hostnode_id"] = "hn-x"
        anon = copy.deepcopy(good)
        del anon["id"]
        weird = copy.deepcopy(good)
        weird["id"] = "hn-w"
        weird["available_resources"]["available_ports"] = ["20022-20030", "abc", None, "20040"]
        self.fake.hostnodes = [noid, anon, weird, "junk"]
        offs = self.p.offers("4090", limit=0)
        self.assertEqual(sorted(o["hostnode_id"] for o in offs), ["hn-w", "hn-x"])
        self.assertEqual(next(o for o in offs if o["hostnode_id"] == "hn-w")["ports"], [20040])

    def test_any_stop_like_status_after_ready_is_gone(self):
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        rec["ready_at"] = 1
        for st in ("stoppeddisassociated", "StoppedReassociating", "shutoff", "suspended", "powered_off"):
            self.fake.instances[rec["provider_id"]]["status"] = st
            self.assertEqual(self.p.poll(rec)["state"], "gone", st)

    def test_provider_text_is_terminal_safe(self):
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        self.fake.instances[rec["provider_id"]]["status"] = "\x1b]0;pwn\x07booting\x1b[2J"
        r = self.p.poll(rec)
        self.assertEqual(r["state"], "loading")
        self.assertNotIn("\x1b", r["msg"])
        self.assertNotIn("\x07", r["msg"])
        self.fake.deploy = lambda body: (503, {"error": "down \x1b[31mred\x1b[0m \x07"})
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec("gpu-x2"), self.p.offers("4090")[0], PUB, {})
        self.assertNotIn("\x1b", str(cm.exception))
        self.assertNotIn("\x07", str(cm.exception))

    def test_gpu_matching_is_whole_word(self):
        m = T.gpu_matches
        self.assertFalse(m("L40", {"v0Name": "l40s-pcie-48gb"}))
        self.assertTrue(m("L40S", {"v0Name": "l40s-pcie-48gb"}))
        self.assertTrue(m("L40", {"v0Name": "l40-pcie-48gb"}))
        self.assertFalse(m("3090", {"v0Name": "geforcertx3090ti-pcie-24gb"}))
        self.assertTrue(m("3090 Ti", {"v0Name": "geforcertx3090ti-pcie-24gb"}))
        self.assertTrue(m("RTX 4090", {"displayName": "NVIDIA GeForce RTX 4090 PCIe 24GB"}))
        self.assertTrue(m("A1000", {"displayName": "NVIDIA RTX A1000 8GB"}))
        self.assertFalse(m("A100", {"displayName": "NVIDIA RTX A1000 8GB"}))
        self.assertTrue(m("V100", {"v0Name": "teslav100-sxm2-16gb"}))
        self.assertTrue(m("H100 SXM5", {"v0Name": "h100-sxm5-80gb"}))

    # -------------------------------------------------------- key handling
    def test_ready_and_missing_key(self):
        self.assertEqual(self.p.ready(), (True, ""))
        p = self.make(key=None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("TENSORDOCK_API_KEY", why)
        with self.assertRaises(LpError) as cm:
            p.offers("4090")
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(self.fake.calls, [])

    def test_env_key_and_base(self):
        old = {k: os.environ.get(k) for k in ("TENSORDOCK_API_KEY", "TENSORDOCK_API_TOKEN", "LP_GPUPROV_TENSORDOCK_BASE")}
        try:
            os.environ.pop("TENSORDOCK_API_KEY", None)
            os.environ["TENSORDOCK_API_TOKEN"] = KEY
            os.environ["LP_GPUPROV_TENSORDOCK_BASE"] = self.base
            p = T.TensorDockRental(owner_id=lambda: OWNER)
            self.assertEqual(p.ready(), (True, ""))
            self.assertEqual(len(p.offers("4090")), 2)
            os.environ["TENSORDOCK_API_KEY"] = KEY
            os.environ.pop("TENSORDOCK_API_TOKEN")
            self.assertEqual(len(T.TensorDockRental().offers("4090")), 2)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_redaction(self):
        self.assertNotIn(KEY, repr(self.p))
        self.assertNotIn(KEY, str(vars(self.p)))
        self.fake.echo_key = True
        with self.assertRaises(LpError) as cm:
            self.p.offers("4090")
        self.assertNotIn(KEY, str(cm.exception))
        self.assertIn("***", str(cm.exception))
        bad = self.make(key="tdk_WRONG_KEY_SECRET")
        self.fake.echo_key = False
        with self.assertRaises(LpError) as cm:
            bad.offers("4090")
        self.assertEqual(cm.exception.code, 3)
        self.assertNotIn("tdk_WRONG_KEY_SECRET", str(cm.exception))

    def test_api_down_degrades_plainly(self):
        p = T.TensorDockRental(key=lambda: KEY, base="http://127.0.0.1:9", timeout=2)
        with self.assertRaises(LpError) as cm:
            p.offers("4090")
        self.assertIn("does not answer", str(cm.exception))
        self.assertNotIn(KEY, str(cm.exception))

    # -------------------------------------------------------- end to end: the real read-only CLI as a subprocess
    def test_cli_end_to_end(self):
        env = dict(os.environ, TENSORDOCK_API_KEY=KEY, LP_GPUPROV_TENSORDOCK_BASE=self.base, PYTHONPATH=ROOT)
        env.pop("TENSORDOCK_API_TOKEN", None)
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.tensordock", "offers", "RTX4090", "--json"], env=env,
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual([o["hostnode_id"] for o in d["offers"]], ["hn-b", "hn-a"])
        self.assertNotIn(KEY, r.stdout + r.stderr)
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.tensordock", "ready", "--json"], env=env,
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual((r.returncode, json.loads(r.stdout)["ready"]), (0, True))
        env.pop("TENSORDOCK_API_KEY")
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.tensordock", "ready", "--json"], env=env,
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ready"])
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.tensordock", "nope", "--json"], env=env,
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage", json.loads(r.stdout)["error"])


if __name__ == "__main__":
    unittest.main()
