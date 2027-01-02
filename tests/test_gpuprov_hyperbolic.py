"""lp.gpuprov.hyperbolic against the gpukit fake (tests/gpukit/hyperbolic_fake.py: Hyperbolic's marketplace wire format over
the kit's RentalModel on 127.0.0.1). All 16 gpukit conformance scenarios, plus Hyperbolic specifics: an offer that
disappears mid-rent (OfferTaken), the MaybeRented path (create answered without an id / did not answer) and adopt finding
that box later, the deadline stop, cost/balance, ssh command, key redaction and the read-only CLI as a subprocess.
No real Hyperbolic call, no rental, no spend. stdlib only."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
from lp.util import LpError  # noqa: E402
from lp.gpuprov import hyperbolic as H  # noqa: E402
from gpukit import conformance as K  # noqa: E402
from gpukit.fakerental import FakeRentalServer  # noqa: E402
from gpukit.hyperbolic_fake import HyperbolicDialect, kit_adapter  # noqa: E402

PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY lpc"
T0 = 1_800_000_000


class Conformance(unittest.TestCase):
    def test_all_gpukit_scenarios(self):
        key = K.new_key()
        with kit_adapter(key) as (factory, fake):
            r = K.run_conformance(factory, fake, raise_on_fail=False)
        self.assertTrue(r.ok, str(r))
        self.assertEqual(len([x for x in r.results if not x.skipped]), len(K.SCENARIOS))

    def test_all_gpukit_scenarios_when_create_names_the_instance(self):
        key = K.new_key()
        with kit_adapter(key, named=True) as (factory, fake):
            r = K.run_conformance(factory, fake, raise_on_fail=False)
        self.assertTrue(r.ok, str(r))


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.key = K.new_key()
        self.dialect = HyperbolicDialect()
        self.fake = FakeRentalServer(key=self.key, dialect=self.dialect).start()
        self.fake.model.gone_after = 1
        self.tmp = tempfile.mkdtemp(prefix="lp-hyperbolic-test-")
        self.records = {}
        self.clock = Clock()
        self.p = self.make()

    def tearDown(self):
        self.fake.stop()
        if os.path.basename(self.tmp).startswith("lp-hyperbolic-test-"):
            shutil.rmtree(self.tmp, ignore_errors=True)

    def save(self, rec):
        self.records[rec["id"]] = dict(rec)

    def load(self, mid):
        if mid not in self.records:
            raise LpError("no record %s" % mid)
        return self.records[mid]

    def known(self):
        return {r["provider_id"] for r in self.records.values() if r.get("provider_id")}

    def make(self, key="default", **kw):
        k = self.key if key == "default" else key
        args = dict(key=lambda: k, base=self.fake.base_url, known_ids=self.known, save=self.save, load=self.load,
                    journal=os.path.join(self.tmp, "journal.json"), clock=self.clock, sleep=lambda s: None, stop_interval=0)
        args.update(kw)
        return H.HyperbolicRental(**args)

    def rec(self, rid="gpu-abc123", deadline=T0 + 3600):
        return {"id": rid, "lpc": True, "provider": "hyperbolic", "deadline": deadline}

    def rent_running(self, rid="gpu-abc123", gpu="RTX4090", **kw):
        rec = self.rec(rid, **kw)
        self.p.rent(rec, self.p.offers(gpu)[0], PUB, {"max_price": 5, "hours": 1})
        for _ in range(10):
            st = self.p.poll(rec)
            if st["state"] == "running":
                rec["ready_at"] = self.clock.t
                return rec, st
        self.fail("never running")


class Offers(Base):
    def test_offers_shape_sorted_and_filtered(self):
        offs = self.p.offers("any", limit=0)
        # DEFAULT_OFFERS: 6, minus the free one and the fully reserved one
        self.assertEqual([o["dph"] for o in offs], [0.22, 0.39, 0.55, 1.49])
        o = self.p.offers("RTX 4090")[0]
        self.assertEqual((o["id"], o["gpu"], o["dph"], o["gpu_dph"], o["provider"]),
                         ("cl-o-4090-a/node-o-4090-a", "NVIDIA RTX 4090", 0.39, 0.39, "hyperbolic"))
        self.assertEqual((o["vram_gb"], o["disk_gb"], o["free_gpus"], o["where"]), (24, 500, 6, "us-east"))
        self.assertEqual([x["gpu"] for x in self.p.offers("A100")], ["NVIDIA A100 80GB"])
        self.assertEqual(self.p.offers("4090", disk_gb=1000), [])        # more disk than the node has
        self.assertEqual(len(self.p.offers("any", limit=2)), 2)

    def test_gpu_matching_is_whole_word(self):
        m = H.gpu_matches
        self.assertTrue(m("H100", "NVIDIA-H100-80GB-HBM3"))
        self.assertTrue(m("h100 80gb", "NVIDIA-H100-80GB-HBM3"))
        self.assertFalse(m("A100", "NVIDIA-RTX-A1000"))
        self.assertTrue(m("A1000", "NVIDIA-RTX-A1000"))
        self.assertFalse(m("L40", "NVIDIA-L40S"))
        self.assertFalse(m("3090", "NVIDIA-GeForce-RTX-3090-Ti"))
        self.assertTrue(m("3090 Ti", "NVIDIA-GeForce-RTX-3090-Ti"))
        self.assertTrue(m("3090", "NVIDIA-GeForce-RTX-3090"))
        self.assertFalse(m("4080", "NVIDIA-GeForce-RTX-4080-SUPER"))
        self.assertTrue(m("4090", "NVIDIA-GeForce-RTX-4090"))
        self.assertTrue(m("any", "whatever"))

    def test_odd_nodes_are_skipped(self):
        good = {"id": "n1", "cluster_name": "c", "status": "node_ready", "gpus_total": 1, "gpus_reserved": 0,
                "hardware": {"gpus": [{"model": "NVIDIA-H100-80GB-HBM3", "ram": 81559}]}, "pricing": {"price": {"amount": 150}}}
        bad = [dict(good, id=None), dict(good, status="node_offline"), dict(good, reserved=True), dict(good, gpus_reserved=1),
               dict(good, pricing={"price": {"amount": 0}}), dict(good, hardware={"gpus": []}), "junk", dict(good, id={"x": 1})]
        self.p.nodes = lambda: bad + [good]
        offs = self.p.offers("H100")
        self.assertEqual([(o["node_name"], o["dph"], o["vram_gb"], o["disk_gb"]) for o in offs], [("n1", 1.5, 80, None)])


class Lifecycle(Base):
    def test_rent_poll_ssh_cost_stop(self):
        rec, st = self.rent_running()
        self.assertEqual(rec["provider_id"], "i0001")
        self.assertTrue(rec["label"].startswith("hyperbolic:node-o-4090-a"))
        body = self.dialect.create_bodies[0]
        self.assertEqual(body, {"cluster_name": "cl-o-4090-a", "node_name": "node-o-4090-a", "gpu_count": 1,
                                "ssh_public_key": PUB})
        self.assertEqual(st["conn"], {"host": "127.0.0.1", "port": 22001, "user": "root"})
        self.assertEqual(self.p.ssh_command(rec), "ssh root@127.0.0.1 -p 22001")
        self.assertEqual(self.records["gpu-abc123"]["provider_id"], "i0001")
        self.clock.t = T0 + 1800
        self.assertEqual(self.p.cost(rec), {"dph": 0.39, "hours": 0.5, "usd": 0.195})
        self.assertFalse(self.p.gone(rec))
        self.p.stop(rec)
        self.assertTrue(self.p.gone(rec))
        self.assertFalse(self.fake.listed("i0001"))
        self.assertEqual(self.p._jread(), {})          # journal entry dropped once it ended
        self.p.stop(rec)                               # a second stop of a gone box is fine
        self.assertEqual(self.p.poll(rec)["state"], "gone")
        self.assertEqual(self.p.balance(), 12.34)

    def test_max_price_refuses_without_renting(self):
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec(), self.p.offers("A100")[0], PUB, {"max_price": 1.0})
        self.assertNotIsInstance(cm.exception, H.OfferTaken)
        self.assertIn("above your max", str(cm.exception))
        self.assertEqual(self.fake.model.instances, {})

    def test_after_ssh_deadline_guard(self):
        rec, _ = self.rent_running()
        ran = []
        self.p.after_ssh(rec, lambda cmd: ran.append(cmd) or SimpleNamespace(stdout="guard-ok\n"))
        self.assertIn(" 3600 ", ran[0])
        self.assertEqual(rec["guard"], "deadline-poweroff")
        with self.assertRaises(LpError) as cm:
            self.p.after_ssh(rec, lambda cmd: SimpleNamespace(stdout="guard-missing\n"))
        self.assertNotIn("stopped now", str(cm.exception))     # the session stops it; the text must not claim it is done
        self.assertIn("lpc gpu stop " + rec["id"], str(cm.exception))
        self.p.after_ssh(dict(rec, deadline=None), lambda cmd: self.fail("no deadline: no guard"))
        self.assertFalse(H.GUARD_VERIFIED)

    def test_guard_script_is_valid_sh(self):
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no sh")
        r = subprocess.run([sh, "-n"], input=H.DEADLINE_GUARD.replace("SECS", "60"), text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_parse_ssh(self):
        self.assertEqual(H.parse_ssh("ssh ubuntu@abc.hyperbolic.xyz -p 31234"),
                         {"host": "abc.hyperbolic.xyz", "port": 31234, "user": "ubuntu"})
        self.assertEqual(H.parse_ssh("ssh -p 2222 -o StrictHostKeyChecking=no root@1.2.3.4"),
                         {"host": "1.2.3.4", "port": 2222, "user": "root"})
        self.assertEqual(H.parse_ssh("ssh user@host"), {"host": "host", "port": 22, "user": "user"})
        for bad in (None, "", "not ssh", "ssh a@b -p 99999", "ssh a@b;rm -rf / -p 22", "ssh a@b -p x", 42):
            self.assertIsNone(H.parse_ssh(bad), bad)

    def test_not_listed_yet_is_loading_then_gone(self):
        rec = self.rec()
        rec.update({"provider_id": "i9999", "billing_start": T0})
        self.assertEqual(self.p.poll(rec)["state"], "loading")
        self.clock.t = T0 + H.LIST_GRACE_S + 1
        self.assertEqual(self.p.poll(rec)["state"], "gone")

    def test_offline_after_ready_is_gone_but_still_needs_stop(self):
        rec, _ = self.rent_running()
        orig = self.dialect._inst

        def offline(model, v):
            d = orig(model, v)
            d["instance"]["status"] = "offline"
            return d
        self.dialect._inst = offline
        self.assertEqual(self.p.poll(rec)["state"], "gone")
        self.assertFalse(self.p.gone(rec))                 # still listed: terminate must end it
        self.dialect._inst = orig
        self.p.stop(rec)
        self.assertTrue(self.p.gone(rec))

    def test_terminate_refused_or_stuck_raises(self):
        rec, _ = self.rent_running()
        self.fake.fail("destroy", times=None, status=500)
        with self.assertRaises(LpError) as cm:
            self.p.stop(rec)
        self.assertIn("did not terminate", str(cm.exception))
        self.fake.clear_faults()
        self.fake.stick(rec["provider_id"])
        with self.assertRaises(LpError) as cm:
            self.make(stop_tries=3).stop(rec)
        self.assertIn("still listed", str(cm.exception))


class OfferTakenMidRent(Base):
    def test_node_disappears_between_offers_and_rent(self):
        offs = self.p.offers("RTX4090")
        self.assertEqual([o["node_name"] for o in offs], ["node-o-4090-a", "node-o-4090-b"])
        self.dialect.gone_nodes.add("o-4090-a")            # the node left the marketplace after our search: HTTP 404
        rec = self.rec()
        with self.assertRaises(H.OfferTaken) as cm:
            self.p.rent(rec, offs[0], PUB, {})
        self.assertTrue(issubclass(H.OfferTaken, LpError))
        self.assertTrue(getattr(cm.exception, "offer_taken", False))   # the bridge maps this to M5's OfferTaken
        self.assertNotIn("provider_id", rec)
        self.assertEqual(self.fake.model.instances, {})
        self.assertEqual(self.p._jread(), {})
        self.p.rent(rec, offs[1], PUB, {})                 # the caller tries the next one
        self.assertEqual(self.fake.instance(rec["provider_id"])["offer_id"], "o-4090-b")

    def test_gpus_taken_between_offers_and_rent(self):
        off = self.p.offers("RTX4090")[0]
        self.fake.model.sold_out = True                    # HTTP 400 "Not enough GPUs available"
        with self.assertRaises(H.OfferTaken):
            self.p.rent(self.rec(), off, PUB, {})
        self.assertEqual(self.fake.model.instances, {})

    def test_conflict_is_offer_taken(self):
        off = self.p.offers("RTX4090")[0]
        self.fake.fail("create", status=409, message="node already reserved")
        with self.assertRaises(H.OfferTaken):
            self.p.rent(self.rec(), off, PUB, {})

    def test_account_errors_are_not_offer_taken(self):
        off = self.p.offers("RTX4090")[0]
        for status, msg, word in ((402, "Payment required", "balance"), (400, "Insufficient credits in your wallet", "balance"),
                                  (400, "ssh key not found", "ssh key not found"),
                                  (400, "cluster does not exist", "cluster does not exist")):
            self.fake.fail("create", status=status, message=msg)
            with self.assertRaises(LpError) as cm:
                self.p.rent(self.rec(), off, PUB, {})
            self.assertNotIsInstance(cm.exception, H.OfferTaken)
            self.assertNotIsInstance(cm.exception, H.MaybeRented)
            self.assertIn(word, str(cm.exception))
            self.assertEqual(self.p._jread(), {})
        self.assertEqual(self.fake.model.instances, {})

    def test_server_error_on_create_keeps_the_journal_and_is_maybe_rented(self):
        off = self.p.offers("RTX4090")[0]
        for status in H.SERVER_UNSURE:
            self.fake.fail("create", status=status, message="Bad Gateway")
            rec = self.rec("gpu-s%d" % status)
            with self.assertRaises(H.MaybeRented) as cm:
                self.p.rent(rec, off, PUB, {})
            self.assertNotIsInstance(cm.exception, H.OfferTaken)
            self.assertIn("HTTP %d" % status, str(cm.exception))
            self.assertIn(rec["id"], self.p._jread())          # adopt() can still find a box made behind the 5xx
        self.assertEqual(self.fake.model.instances, {})

    def test_gateway_error_after_the_box_was_made_binds_it(self):
        off = self.p.offers("4090")[0]
        orig = self.p.call

        def call(method, path, body=None, ok404=False):
            r = orig(method, path, body, ok404=ok404)
            if path.endswith("/create"):
                e = LpError("Hyperbolic answered HTTP 502: Bad Gateway", code=4)
                e.http = 502
                raise e
            return r
        self.p.call = call
        rec = self.rec()
        self.p.rent(rec, off, PUB, {})
        self.assertEqual(rec["provider_id"], "i0001")
        self.assertEqual(self.p._jread()[rec["id"]]["provider_id"], "i0001")

    def test_create_endpoint_404_is_not_offer_taken(self):
        off = self.p.offers("4090")[0]
        orig = self.p.call

        def call(method, path, body=None, ok404=False):
            if path.endswith("/create"):
                path = "/v1/moved/create"                  # the fake answers {"error": "unknown path"} with 404
            return orig(method, path, body, ok404=ok404)
        self.p.call = call
        rec = self.rec()
        with self.assertRaises(LpError) as cm:
            self.p.rent(rec, off, PUB, {})
        self.assertNotIsInstance(cm.exception, H.OfferTaken)
        self.assertEqual(cm.exception.code, 4)
        self.assertIn("endpoint not found", str(cm.exception))
        self.assertIn("nothing was rented", str(cm.exception))
        self.assertEqual(self.p._jread(), {})

    def test_list_down_before_rent_rents_nothing(self):
        off = self.p.offers("RTX4090")[0]
        self.fake.fail("list", status=503)
        with self.assertRaises(LpError) as cm:
            self.p.rent(self.rec(), off, PUB, {})
        self.assertIn("nothing was rented", str(cm.exception))
        self.assertEqual(self.fake.model.calls["create"], 0)


class EndpointMissing(Base):
    """a 404 on list/marketplace/balance means the API is not there: never 'nothing rented' or 'it is gone'"""

    def test_every_endpoint_404_never_reports_gone_or_stopped(self):
        rec, _ = self.rent_running()
        jbefore = self.p._jread()
        self.assertIn(rec["id"], jbefore)
        wrong = self.make(base=self.fake.base_url + "/wrong")      # every path answers 404
        for fn in (wrong.instances, lambda: wrong.offers("4090"), wrong.balance, lambda: wrong.poll(rec),
                   lambda: wrong.gone(rec), lambda: wrong.stop(rec), lambda: wrong.ssh_command(rec)):
            with self.assertRaises(LpError) as cm:
                fn()
            self.assertEqual(cm.exception.code, 4)
            self.assertIn("endpoint not found", str(cm.exception))
        self.assertEqual(self.p._jread(), jbefore)                 # stop failed: the journal keeps the entry
        self.assertTrue(self.fake.listed(rec["provider_id"]))
        self.assertEqual(wrong.adopt()[0][:22], "hyperbolic list failed")

    def test_terminate_404_is_fine_only_once_a_real_list_confirms(self):
        rec, _ = self.rent_running()
        orig = self.p.call

        def call(method, path, body=None, ok404=False):
            if path.endswith("/terminate"):
                return orig(method, "/v1/moved/terminate", body, ok404=ok404)      # 404, box untouched
            return orig(method, path, body, ok404=ok404)
        self.p.call = call
        p = self.p
        p.stop_tries = 2
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("still listed", str(cm.exception))
        self.assertIn(rec["id"], p._jread())


class MaybeRentedPath(Base):
    def test_create_named_instance_is_used(self):
        self.dialect.named = True
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        self.assertEqual(rec["provider_id"], "i0001")

    def test_create_answer_lost_finds_the_box_by_list_diff(self):
        off = self.p.offers("4090")[0]
        orig = self.p.call

        def call(method, path, body=None, ok404=False):
            r = orig(method, path, body, ok404=ok404)
            if path.endswith("/create"):
                raise LpError("Hyperbolic does not answer (timed out)", code=4)
            return r
        self.p.call = call
        rec = self.rec()
        self.p.rent(rec, off, PUB, {})
        self.assertEqual(rec["provider_id"], "i0001")

    def test_no_answer_and_no_new_box_is_maybe_rented_then_adopt_finds_it(self):
        off = self.p.offers("4090")[0]
        orig = self.p.call
        state = {"hide": True}

        def call(method, path, body=None, ok404=False):
            if path.endswith("/create"):
                orig(method, path, body, ok404=ok404)       # the box IS made ...
                raise LpError("Hyperbolic does not answer (timed out)", code=4)
            code, d = orig(method, path, body, ok404=ok404)
            if path == "/v1/marketplace/instances" and state["hide"] and self.fake.model.calls["create"]:
                d = {"instances": []}                       # ... but not listed yet
            return code, d
        self.p.call = call
        rec = self.rec()
        with self.assertRaises(H.MaybeRented) as cm:
            self.p.rent(rec, off, PUB, {})
        self.assertNotIsInstance(cm.exception, H.OfferTaken)
        self.assertIn("may exist", str(cm.exception))
        self.assertIn("did not answer", str(cm.exception))
        self.assertNotIn("provider_id", rec)
        self.assertTrue(self.records["gpu-abc123"].get("label"))          # saved before the create call
        self.assertIn("gpu-abc123", self.p._jread())                      # the journal keeps it for adopt
        state["hide"] = False                                             # Hyperbolic lists it now
        notes = self.p.adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("gpu-abc123", notes[0])
        r = self.records["gpu-abc123"]
        self.assertEqual((r["provider_id"], r["state"], r["dph"], r["deadline"]), ("i0001", "running", 0.39, T0 + 3600))
        self.assertEqual(self.p.adopt(), [])                              # known now: no second note
        self.p.stop(r)
        self.assertEqual(self.p._jread(), {})

    def test_success_without_id_and_two_new_boxes_never_guesses(self):
        off = self.p.offers("4090")[0]
        orig, orig_inst = self.dialect.handle, self.dialect._inst

        def handle(model, method, path, query, body, auth):
            out = orig(model, method, path, query, body, auth)
            if path.endswith("/create"):
                model.seed("someone", dph=0.5)              # another box appeared at the same moment
            return out

        def same_node(model, v):
            d = orig_inst(model, v)
            d["instance"]["node_name"] = "node-x"           # both report the same node: cannot tell them apart
            return d
        self.dialect.handle = handle
        self.dialect._inst = same_node
        rec = self.rec()
        with self.assertRaises(H.MaybeRented):
            self.p.rent(rec, off, PUB, {})
        self.assertNotIn("provider_id", rec)
        notes = self.p.adopt()
        self.assertTrue(any("could be gpu-abc123" in n for n in notes), notes)
        self.assertNotIn("provider_id", self.records["gpu-abc123"])

    def test_adopt_leaves_known_foreign_and_unrelated_boxes(self):
        rec, _ = self.rent_running()
        self.fake.seed("not-ours")
        self.assertEqual(self.p.adopt(), [])                # known record: nothing to do
        self.records.clear()
        notes = self.p.adopt()
        self.assertEqual(len(notes), 1)
        self.assertEqual(set(self.records), {"gpu-abc123"})
        self.assertEqual(self.records["gpu-abc123"]["provider_id"], rec["provider_id"])

    def test_adopt_merges_into_the_record_saved_before_create(self):
        rec = self.rec()
        self.p.rent(rec, self.p.offers("4090")[0], PUB, {})
        stored = dict(self.records["gpu-abc123"])
        stored.pop("provider_id")
        stored.update({"image": "lpc-gpu", "max_hours": 2, "billing_start": 1000})
        self.records["gpu-abc123"] = stored                  # crash between create and the second save
        self.p.adopt()
        r = self.records["gpu-abc123"]
        self.assertEqual((r["image"], r["max_hours"], r["billing_start"], r["provider_id"]), ("lpc-gpu", 2, 1000, "i0001"))

    def test_adopt_list_down_is_a_note_and_empty_journal_is_silent(self):
        self.assertEqual(self.p.adopt(), [])                 # nothing rented here: nothing to find
        self.fake.fail("list", times=1, status=503)
        self.assertIn("list failed", self.p.adopt()[0])      # even then a failing list is said plainly
        self.rent_running()
        self.records.clear()
        self.fake.fail("list", times=None, status=503)
        notes = self.p.adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("list failed", notes[0])

    def test_stale_journal_entries_expire(self):
        self.p._jset("gpu-old", t=T0 - H.JOURNAL_TTL_S - 10, node="n", before=[])
        self.p._jset("junk-id", t=T0, node="n", before=[])
        self.rent_running()                                  # forces a list call in adopt
        self.assertEqual(self.p.adopt(), [])
        self.assertEqual(set(self.p._jread()), {"gpu-abc123"})


class DeadlineStop(Base):
    def test_poll_past_deadline_terminates(self):
        rec, _ = self.rent_running(deadline=T0 + 600)
        self.clock.t = T0 + 599
        self.assertEqual(self.p.poll(rec)["state"], "running")
        self.clock.t = T0 + 601
        st = self.p.poll(rec)
        self.assertEqual(st["state"], "gone")
        self.assertIn("deadline reached", st["msg"])
        self.assertIn("$0.07", st["msg"])                     # 0.39 $/h x 601 s
        self.assertFalse(self.fake.listed(rec["provider_id"]))
        self.assertEqual(self.records["gpu-abc123"]["end_reason"], "deadline")
        self.assertEqual(self.records["gpu-abc123"]["ended"], T0 + 601)

    def test_deadline_terminate_refused_raises_loudly(self):
        rec, _ = self.rent_running(deadline=T0 + 60)
        self.clock.t = T0 + 61
        self.fake.fail("destroy", times=None, status=500)
        with self.assertRaises(LpError) as cm:
            self.p.poll(rec)
        self.assertIn("may still bill", str(cm.exception))
        self.assertTrue(self.fake.listed(rec["provider_id"]))

    def test_no_deadline_never_stops(self):
        rec, _ = self.rent_running(deadline=None)
        self.clock.t = T0 + 10 ** 6
        self.assertEqual(self.p.poll(rec)["state"], "running")


class Keys(Base):
    def test_ready_and_missing_key(self):
        self.assertEqual(self.p.ready(), (True, ""))
        p = self.make(key=None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("HYPERBOLIC_API_KEY", why)
        self.assertIn("lpc connect hyperbolic", why)
        with self.assertRaises(LpError) as cm:
            p.offers("4090")
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_wrong_key_and_echoed_key(self):
        with self.assertRaises(LpError) as cm:
            self.make(key="hb_WRONG_KEY_SECRET_123").offers("4090")  # gitleaks:allow (made-up test value)
        self.assertEqual(cm.exception.code, 3)
        self.assertNotIn("hb_WRONG_KEY_SECRET_123", str(cm.exception))
        self.fake.fail("offers", status=500, echo_auth=True)
        with self.assertRaises(LpError) as cm:
            self.p.offers("4090")
        self.assertNotIn(self.key, str(cm.exception))
        self.assertIn("***", str(cm.exception))
        self.assertNotIn(self.key, repr(self.p) + str(vars(self.p)))

    def test_api_down_degrades_plainly(self):
        p = H.HyperbolicRental(key=lambda: self.key, base="http://127.0.0.1:9", timeout=2)
        with self.assertRaises(LpError) as cm:
            p.offers("4090")
        self.assertIn("does not answer", str(cm.exception))
        self.assertNotIn(self.key, str(cm.exception))

    def test_provider_text_is_terminal_safe(self):
        rec, _ = self.rent_running()
        orig = self.dialect._inst

        def evil(model, v):
            d = orig(model, v)
            d["instance"]["status"] = "\x1b]0;pwn\x07booting\x1b[2J"
            return d
        self.dialect._inst = evil
        st = self.p.poll(rec)
        self.assertNotIn("\x1b", st["msg"])
        self.assertNotIn("\x07", st["msg"])
        self.fake.fail("offers", status=503, message="down \x1b[31mred\x1b[0m \x07")
        with self.assertRaises(LpError) as cm:
            self.p.offers("4090")
        self.assertNotIn("\x1b", str(cm.exception))


class JournalLock(Base):
    def test_parallel_writers_lose_no_entry(self):
        import threading
        ps = [self.make() for _ in range(4)]

        def work(k):
            for i in range(15):
                ps[k]._jset("gpu-t%d-%d" % (k, i), t=i, before=[])
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(self.p._jread()), 60)
        self.assertFalse(os.path.exists(self.p.journal_path + ".lock"))

    def test_stale_lock_is_taken_over(self):
        lock = self.p.journal_path + ".lock"
        os.makedirs(lock)
        old = __import__("time").time() - 120
        os.utime(lock, (old, old))
        self.p._jset("gpu-x1", t=1)
        self.assertIn("gpu-x1", self.p._jread())
        self.assertFalse(os.path.exists(lock))

    def test_unwritable_journal_rents_nothing_with_a_plain_error(self):
        blocker = os.path.join(self.tmp, "afile")
        with open(blocker, "w") as f:
            f.write("x")
        p = self.make(journal=os.path.join(blocker, "sub", "journal.json"))    # parent is a file: cannot write
        with self.assertRaises(LpError) as cm:
            p.rent(self.rec(), p.offers("4090")[0], PUB, {})
        self.assertIn("nothing was rented", str(cm.exception))
        self.assertEqual(self.fake.model.calls["create"], 0)


class CliEndToEnd(Base):
    def run_cli(self, *args, key=True, base=None):
        env = dict(os.environ, LP_GPUPROV_HYPERBOLIC_BASE=base or self.fake.base_url, PYTHONPATH=ROOT,
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", LP_HOME=self.tmp)
        env.pop("HYPERBOLIC_API_TOKEN", None)
        if key:
            env["HYPERBOLIC_API_KEY"] = self.key
        else:
            env.pop("HYPERBOLIC_API_KEY", None)
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.hyperbolic"] + list(args), env=env, capture_output=True,
                           text=True, timeout=60, cwd=ROOT)
        self.assertNotIn(self.key, r.stdout + r.stderr)
        return r

    def test_cli_says_api_missing_instead_of_empty(self):
        for args in (("ls", "--json"), ("offers", "4090", "--json"), ("balance", "--json")):
            r = self.run_cli(*args, base=self.fake.base_url + "/wrong")
            self.assertEqual(r.returncode, 4, (args, r.stdout, r.stderr))
            d = json.loads(r.stdout)
            self.assertEqual(d["code"], 4)
            self.assertIn("endpoint not found", d["error"])
            self.assertNotIn("instances", d)
            self.assertNotIn("offers", d)
        r = self.run_cli("ls", base=self.fake.base_url + "/wrong")
        self.assertEqual(r.returncode, 4)
        self.assertNotIn("no Hyperbolic instances", r.stdout)

    def test_cli(self):
        r = self.run_cli("offers", "RTX4090", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual([o["dph"] for o in d["offers"]], [0.39, 0.55])
        r = self.run_cli("offers", "H100")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "no Hyperbolic offers for H100"))
        r = self.run_cli("balance", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["balance_usd"]), (0, 12.34))
        self.rent_running()
        r = self.run_cli("ls", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)["instances"]
        self.assertEqual([(x["id"], x["status"], x["ssh"]) for x in rows], [("i0001", "online", "ssh root@127.0.0.1 -p 22001")])
        r = self.run_cli("ready", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["ready"]), (0, True))
        r = self.run_cli("ready", "--json", key=False)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ready"])
        r = self.run_cli("offers", "--json", key=False)
        self.assertEqual((r.returncode, json.loads(r.stdout)["code"]), (2, 2))
        r = self.run_cli("nope", "--json")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage", json.loads(r.stdout)["error"])


if __name__ == "__main__":
    unittest.main()
