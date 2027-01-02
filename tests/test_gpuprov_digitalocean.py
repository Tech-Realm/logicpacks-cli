"""lp.gpuprov.digitalocean against the gpukit fake DigitalOcean API (tests/gpukit/digitalocean.py): no real call, no spend.

Covers: the whole gpukit conformance kit (16 scenarios), GPU size parsing and matching (H100, 8x H100, RTX 4000 Ada,
L4 is not L40S, CPU sizes skipped), offers cheapest first with the no-region note, rent with owner/deadline in the name
and tags, ssh key registered once and found again by fingerprint, image by vendor, region fallback on "not available",
OfferTaken (M5's class too), spend guard / save hook / opts refusals that create nothing, a create that answered 5xx
but happened (found by name), 403 GPU access, power off, destroy retried on "pending event", destroy refused -> power
off + "still bills", stuck droplet raises, sweep (own at the deadline, others after the grace, tags that disagree with
the name are never destroyed), adopt, status/cost, token errors and exit codes, 429 retry, https-only base, token
never in any text, and an end-to-end run of the real module in a fresh interpreter (real spend guard and ledger under a
temp LP_HOME) plus the read-only `python -m lp.gpuprov.digitalocean` command.
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from lp.gpuprov import digitalocean as D  # noqa: E402
from lp.util import LpError  # noqa: E402
from gpukit import conformance  # noqa: E402
from gpukit.digitalocean import DigitalOceanDialect, kit_adapter  # noqa: E402
from gpukit.fakerental import FakeRentalServer, contains_key  # noqa: E402

KEY = "dop_v1_lpqa_" + "c0ffee11" * 8
OWNER = "0123456789ab"
OTHER = "fedcba987654"
NOW = 1800000000
OPTS = {"max_price": 10.0, "hours": 1}
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGpukitTESTKEYonlyFORtestsAAAAAAAAAAAAAAAA lpc@test"

OFFERS = (
    {"id": "gpu-h100x1-80gb", "gpu": "H100", "dph": 3.39, "available": True, "region": "nyc2", "vram_gb": 80},
    {"id": "gpu-4000adax1-20gb", "gpu": "RTX 4000 Ada", "dph": 0.76, "available": True, "region": "tor1", "vram_gb": 20},
    {"id": "gpu-l40sx1-48gb", "gpu": "L40S", "dph": 1.57, "available": True, "region": "tor1", "vram_gb": 48},
    {"id": "gpu-h100x8-640gb", "gpu": "H100", "dph": 23.92, "available": False, "region": "nyc2", "vram_gb": 80},
    {"id": "gpu-mi300x1-192gb", "gpu": "MI300X", "dph": 1.99, "available": True, "region": "atl1", "vram_gb": 192},
)


class Base(unittest.TestCase):
    def setUp(self):
        os.environ.pop("NO_PROXY", None)
        self._np = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        self.dialect = DigitalOceanDialect()
        self.fake = FakeRentalServer(key=KEY, dialect=self.dialect, offers=OFFERS, boot_polls=1, gone_after=1).start()
        self.addCleanup(self.fake.stop)
        self.saved = {}
        self.events = []
        self.said = []
        self.now = NOW

    def tearDown(self):
        if self._np is None:
            os.environ.pop("no_proxy", None)
        else:
            os.environ["no_proxy"] = self._np

    def p(self, **kw):
        args = dict(key=lambda: KEY, base=self.fake.root_url + "/v2", save=self.save, owner=lambda: OWNER,
                    known_ids=lambda: [r.get("provider_id") for r in self.saved.values() if r.get("provider_id")],
                    sleep=lambda s: None, say=self.said.append, policy_check=lambda dph, mx, h: {"ok": True, "dph": dph},
                    log=self.events.append, now=lambda: self.now, timeout=5)
        args.update(kw)
        return D.DigitalOceanRental(**args)

    def save(self, rec):
        self.saved[rec["id"]] = dict(rec)

    def rec(self, rid="gpu-abc123"):
        return {"id": rid, "created": NOW, "deadline": NOW + 3600}

    def rent(self, p, gpu="H100", rid="gpu-abc123", opts=None):
        o = p.offers(gpu)[0]
        r = self.rec(rid)
        p.rent(r, o, PUB, dict(opts or OPTS))
        return r, o

    def assertNoKey(self, *things):
        for t in things:
            self.assertFalse(contains_key(str(t), KEY), "token leaked in %r" % (t,))

    def creates(self):
        return [r for r in self.fake.requests if r["method"] == "POST" and r["path"].endswith("/droplets")]


class TestConformance(unittest.TestCase):
    def test_gpukit_conformance_all_scenarios(self):
        key = conformance.new_key()
        with kit_adapter(key) as (make, fake):
            report = conformance.run_conformance(make, fake, raise_on_fail=False)
        self.assertEqual([r.name for r in report.results if not r.ok], [], str(report))
        self.assertEqual(len([r for r in report.results if r.ok and not r.skipped]), len(conformance.SCENARIOS))


class TestSizes(unittest.TestCase):
    def test_size_info_real_shapes(self):
        s = D.size_info({"slug": "gpu-h100x8-640gb", "description": "H100 GPU - 8X", "price_hourly": 23.92,
                         "regions": ["nyc2"], "available": True, "disk": 2046,
                         "gpu_info": {"count": 8, "model": "nvidia_h100", "vram": {"amount": 80, "unit": "gib"}}})
        self.assertEqual((s["gpu"], s["gpus"], s["vram_gb"], s["dph"], s["vendor"]), ("8x H100", 8, 80, 23.92, "nvidia"))
        s = D.size_info({"slug": "gpu-h100x8-640gb", "price_monthly": 672 * 2.0, "regions": []})   # no gpu_info
        self.assertEqual((s["gpu"], s["gpus"], s["vram_gb"], s["dph"]), ("8x H100", 8, 80, 2.0))
        s = D.size_info({"slug": "gpu-4000adax1-20gb", "price_hourly": "0.76", "regions": ["tor1"]})
        self.assertEqual((s["gpu"], s["vram_gb"], s["dph"]), ("RTX 4000 Ada", 20, 0.76))
        self.assertEqual(D.size_info({"slug": "gpu-mi300x1-192gb", "price_hourly": 1.99})["vendor"], "amd")
        self.assertIsNone(D.size_info({"slug": "s-1vcpu-1gb", "price_hourly": 0.009}))
        self.assertIsNone(D.size_info({"slug": 7}))
        self.assertIsNone(D.size_info("nope"))
        self.assertIsNone(D.size_info({"slug": "gpu-h100x1-80gb", "price_hourly": True})["dph"])

    def test_gpu_matches(self):
        m = D.gpu_matches
        self.assertTrue(m("H100", "gpu-h100x1-80gb"))
        self.assertTrue(m("h100 80gb", "gpu-h100x1-80gb"))
        self.assertTrue(m("RTX 4000 Ada", "gpu-4000adax1-20gb", "", "", "RTX 4000 Ada"))
        self.assertTrue(m("RTX4090", "x", "RTX 4090"))
        self.assertTrue(m("MI300X", "gpu-mi300x1-192gb", "", "amd_mi300x"))
        self.assertFalse(m("A10", "gpu-a100x1-80gb", "A100"))
        self.assertFalse(m("L4", "gpu-l40sx1-48gb", "L40S"))
        self.assertFalse(m("H200", "gpu-h100x1-80gb"))
        self.assertFalse(m("", "gpu-h100x1-80gb"))

    def test_fingerprint_is_md5_of_key_bytes(self):
        b = PUB.split()[1]
        raw = base64.b64decode(b + "=" * (-len(b) % 4))
        h = hashlib.md5(raw).hexdigest()
        self.assertEqual(D.fingerprint(PUB), ":".join(h[i:i + 2] for i in range(0, 32, 2)))
        self.assertIsNone(D.fingerprint("ssh-ed25519 !!!notbase64"))
        self.assertIsNone(D.fingerprint(""))

    def test_names_and_tags(self):
        r = {"id": "gpu-abc123", "created": NOW, "deadline": NOW + 3600}
        n = D.make_name(r, OWNER)
        self.assertEqual(n, "lpc-gpu-abc123.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW))
        self.assertEqual(D.parse_name(n), ("gpu-abc123", OWNER, NOW + 3600, NOW))
        self.assertEqual(D.make_tags(r, OWNER), ["lpc", "lpc-owner:" + OWNER, "lpc-deadline:%d" % (NOW + 3600),
                                                 "lpc-id:gpu-abc123"])
        with self.assertRaises(LpError):
            D.make_name({"id": "x" * 80, "created": NOW, "deadline": NOW}, OWNER)
        with self.assertRaises(LpError):
            D.make_name({"id": "bad id/", "created": NOW, "deadline": NOW}, OWNER)
        self.assertIsNone(D.lpc_mark({"name": n, "tags": ["lpc", "lpc-owner:" + OTHER]}))
        self.assertIsNone(D.lpc_mark({"name": n, "tags": ["lpc-deadline:1"]}))
        self.assertEqual(D.lpc_mark({"name": n, "tags": None})[1], OWNER)
        self.assertIsNone(D.lpc_mark({"name": "web-1"}))


class TestOffers(Base):
    def test_cheapest_first_cpu_skipped_no_region_said(self):
        p = self.p()
        offers = p.offers("any", disk_gb=30, limit=10)
        self.assertEqual([o["id"] for o in offers],
                         ["gpu-4000adax1-20gb", "gpu-l40sx1-48gb", "gpu-mi300x1-192gb", "gpu-h100x1-80gb"])
        o = offers[0]
        self.assertEqual((o["provider"], o["gpu"], o["dph"], o["region"], o["vendor"]),
                         ("digitalocean", "RTX 4000 Ada", 0.76, "tor1", "nvidia"))
        self.assertIn("gpu-h100x8-640gb", p.notes[0])
        self.assertEqual(self.said, p.notes)
        self.assertEqual(len(p.offers("any", limit=2)), 2)

    def test_filters(self):
        p = self.p()
        self.assertEqual([o["id"] for o in p.offers("H100")], ["gpu-h100x1-80gb"])
        self.assertEqual([o["id"] for o in p.offers("RTX 4000 Ada")], ["gpu-4000adax1-20gb"])
        self.assertEqual(p.offers("L4"), [])
        self.assertEqual(p.offers("H100", disk_gb=5000), [])

    def test_sizes_pages_until_short_page(self):
        p = self.p()
        p.sizes()
        pages = [r for r in self.fake.requests if r["path"].endswith("/sizes")]
        self.assertEqual(len(pages), 1)
        self.assertIn("per_page=200", pages[0]["query"])


class TestRent(Base):
    def test_full_lifecycle(self):
        p = self.p()
        r, o = self.rent(p)
        did = r["provider_id"]
        self.assertEqual(self.saved[r["id"]]["provider_id"], did)
        body = self.creates()[0]["body"]
        self.assertEqual(body["name"], "lpc-gpu-abc123.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW))
        self.assertEqual(body["tags"], ["lpc", "lpc-owner:" + OWNER, "lpc-deadline:%d" % (NOW + 3600), "lpc-id:gpu-abc123"])
        self.assertEqual((body["size"], body["region"], body["image"]), ("gpu-h100x1-80gb", "nyc2", D.IMAGE_NVIDIA))
        self.assertEqual(body["ssh_keys"], [1000])
        self.assertEqual(self.events[-1]["event"], "rent")
        self.assertFalse(r["box_guard"])
        self.assertEqual(p.poll(r)["state"], "loading")
        st = p.poll(r)
        self.assertEqual(st, {"state": "running", "msg": "starting ssh", "conn": {"host": "127.0.0.1", "port": 22,
                                                                                   "user": "root"}})
        self.assertFalse(p.gone(r))
        s = p.status(dict(r, billing_start=NOW - 1800))
        self.assertEqual((s["state"], s["status"], s["ip"], s["region"], s["size"]),
                         ("running", "active", "127.0.0.1", "nyc2", "gpu-h100x1-80gb"))
        self.assertAlmostEqual(s["cost"], 3.39 / 2, places=3)
        p.stop(r)
        self.assertFalse(self.fake.listed(did))
        self.assertTrue(p.gone(r))
        self.assertEqual(p.poll(r)["state"], "gone")
        self.assertEqual(p.status(r)["state"], "gone")

    def test_ssh_key_registered_once_then_found_by_fingerprint(self):
        p = self.p()
        self.rent(p, rid="gpu-a1")
        self.rent(p, rid="gpu-a2")
        posts = [r for r in self.fake.requests if r["method"] == "POST" and r["path"].endswith("/account/keys")]
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.dialect.keys[0]["fingerprint"], D.fingerprint(PUB))
        other = PUB.rsplit(" ", 1)[0] + " other-comment"
        self.assertEqual(p._ensure_key(other, "x"), 1000)

    def test_key_already_there_uses_fingerprint(self):
        p = self.p()
        self.dialect.keys.append({"id": 5, "fingerprint": D.fingerprint(PUB), "public_key": "", "name": "k"})
        self.assertEqual(p._ensure_key(PUB, "x"), 5)                  # found in the list by fingerprint
        real = self.dialect.handle

        def hide(model, method, path, query, body, auth):           # the list misses it, POST says 422 already in use
            if method == "GET" and path.endswith("/account/keys"):
                return 200, {"ssh_keys": []}
            return real(model, method, path, query, body, auth)
        self.dialect.handle = hide
        self.assertEqual(p._ensure_key(PUB, "x"), D.fingerprint(PUB))
        with self.assertRaises(LpError):
            p._ensure_key("", "x")

    def test_amd_image_and_image_override(self):
        p = self.p()
        self.rent(p, gpu="MI300X", rid="gpu-m1")
        self.assertEqual(self.creates()[-1]["body"]["image"], D.IMAGE_AMD)
        self.rent(p, gpu="L40S", rid="gpu-m2", opts=dict(OPTS, do_image="ubuntu-24-04-x64"))
        self.assertEqual(self.creates()[-1]["body"]["image"], "ubuntu-24-04-x64")

    def test_region_fallback_then_offer_taken(self):
        p = self.p()
        o = dict(p.offers("H100")[0], regions=["nyc2", "ams3"])
        self.dialect.full_regions = {"nyc2"}
        r = self.rec()
        p.rent(r, o, PUB, dict(OPTS))
        self.assertEqual(r["region"], "ams3")
        self.assertEqual([c["body"]["region"] for c in self.creates()], ["nyc2", "ams3"])
        self.dialect.full_regions = {"nyc2", "ams3"}
        r2 = self.rec("gpu-two")
        with self.assertRaises(D.OfferTaken) as cm:
            p.rent(r2, o, PUB, dict(OPTS))
        self.assertIn("nyc2, ams3", str(cm.exception))
        self.assertNotIn("provider_id", r2)

    def test_offer_taken_is_m5_class(self):
        class M5Taken(LpError):
            pass
        p = self.p(offer_taken=M5Taken)
        o = p.offers("H100")[0]
        self.fake.model.sold_out = True
        with self.assertRaises(M5Taken) as cm:
            p.rent(self.rec(), o, PUB, dict(OPTS))
        self.assertIsInstance(cm.exception, D.OfferTaken)
        self.assertIs(D._taken_class(None), D._taken_class(None))

    def test_refusals_create_nothing(self):
        from lp.machine.policy import SpendRefused

        def refuse(dph, mx, h):
            raise SpendRefused("offer $%.3f/h is above --max-price" % dph)
        o = self.p().offers("H100")[0]
        with self.assertRaises(SpendRefused) as cm:
            self.p(policy_check=refuse).rent(self.rec(), o, PUB, dict(OPTS))
        self.assertEqual(cm.exception.code, 4)
        with self.assertRaises(LpError) as cm:
            self.p(save=None).rent(self.rec(), o, PUB, dict(OPTS))
        self.assertIn("save hook", str(cm.exception))
        with self.assertRaises(LpError):
            self.p().rent(self.rec(), o, PUB, {"hours": 1})
        with self.assertRaises(LpError):
            self.p().rent(self.rec(), dict(o, region=None, regions=[]), PUB, dict(OPTS))
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.fake.model.instances, {})

    def test_create_answered_5xx_but_happened(self):
        p = self.p()
        self.dialect.create_then_fail = 500
        r, _ = self.rent(p)
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(self.saved[r["id"]]["provider_id"], r["provider_id"])

    def test_create_5xx_nothing_made_says_so(self):
        p = self.p()
        self.fake.fail("create", times=None, status=500, echo_auth=True)
        with self.assertRaises(D.DigitalOceanError) as cm:
            self.rent(p)
        self.assertIn("nothing bills", str(cm.exception))
        self.assertNoKey(cm.exception)

    def test_create_5xx_and_list_fails_says_may_bill(self):
        # the POST may have reached DigitalOcean before the network/API dropped: a failed lookup is not "not there"
        p = self.p()
        self.fake.fail("create", times=None, status=500, echo_auth=True)
        self.fake.fail("list", times=None, status=503, echo_auth=True)
        with self.assertRaises(D.DigitalOceanError) as cm:
            self.rent(p)
        msg = str(cm.exception)
        self.assertNotIn("nothing bills", msg)
        self.assertIn("could not check", msg)
        self.assertIn("may exist and bill", msg)
        self.assertIn("lpc gpu stop", msg)
        self.assertEqual(cm.exception.code, 12)
        self.assertNoKey(cm.exception)
        rec = self.saved["gpu-abc123"]                   # the record stays (label, no provider_id): adopt()/sweep() find it
        self.assertIn(rec["label"], msg)
        self.assertFalse(rec.get("provider_id"))

    def test_gpu_access_refused(self):
        p = self.p()
        self.dialect.gpu_refused = True
        with self.assertRaises(D.DigitalOceanError) as cm:
            self.rent(p)
        self.assertEqual((cm.exception.code, cm.exception.http), (3, 403))
        self.assertIn("GPU Droplets", str(cm.exception))
        self.assertEqual(len(self.creates()), 1)


class TestStop(Base):
    def test_power_off(self):
        p = self.p()
        r, _ = self.rent(p)
        self.assertTrue(p.power_off(r))
        self.assertEqual(self.dialect.actions, [(r["provider_id"], "power_off")])
        self.assertFalse(p.power_off({"id": "x"}))
        self.assertFalse(p.power_off({"id": "x", "provider_id": "i9999"}))

    def test_destroy_retried_while_pending(self):
        p = self.p()
        r, _ = self.rent(p)
        self.dialect.pending_deletes = 2
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))

    def test_destroy_refused_powers_off_and_says_it_bills(self):
        p = self.p()
        r, _ = self.rent(p)
        self.fake.fail("destroy", times=None, status=500, echo_auth=True)
        with self.assertRaises(LpError) as cm:
            p.stop(r)
        self.assertIn("still bills", str(cm.exception))
        self.assertIn("lpc gpu stop gpu-abc123", str(cm.exception))
        self.assertEqual(self.dialect.actions[-1][1], "power_off")
        self.assertNoKey(cm.exception)
        self.fake.clear_faults()
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))

    def test_stuck_raises(self):
        p = self.p(stop_timeout=20, stop_step=5)
        r, _ = self.rent(p)
        self.fake.stick(r["provider_id"])
        with self.assertRaises(LpError) as cm:
            p.stop(r)
        self.assertIn("may still bill", str(cm.exception))

    def test_stop_without_id_and_already_gone(self):
        p = self.p()
        p.stop({"id": "x"})
        p.stop({"id": "x", "provider_id": "i9999"})       # 404 on delete = already gone
        self.assertTrue(p.gone({"id": "x"}))


class TestSweepAdopt(Base):
    def test_sweep_deadlines(self):
        p = self.p()
        mine, _ = self.rent(p, rid="gpu-mine")
        self.now = NOW + 3601
        theirs = self.fake.seed("lpc-gpu-theirs.o%s.d%d.c%d" % (OTHER, NOW + 3600, NOW))
        liar = self.fake.seed("lpc-gpu-liar.o%s.d%d.c%d" % (OWNER, NOW, NOW))
        self.dialect.tags[liar] = ["lpc", "lpc-owner:" + OTHER]
        notes = p.sweep()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("gpu-mine", notes[0])
        self.assertEqual(self.events[-1]["event"], "deadline-stop")
        self.now = NOW + 3600 + D.DEADLINE_GRACE + 1
        notes = p.sweep()
        self.assertTrue(any("gpu-theirs" in n for n in notes), notes)
        self.assertTrue(self.fake.listed(liar))
        self.fake.fail("list", times=None, status=503)
        self.assertIn("list failed", p.sweep()[0])

    def test_adopt_orphans_only_mine(self):
        p = self.p()
        r, _ = self.rent(p, rid="gpu-lost")
        foreign = self.fake.seed(r["label"].replace(OWNER, OTHER))
        self.fake.seed("my-web-server")
        self.saved.clear()
        notes = p.adopt()
        self.assertEqual(len(p.adopted), 1)
        a = self.saved["gpu-lost"]
        self.assertEqual((a["provider_id"], a["provider"], a["dph"], a["region"], a["deadline"], a["gpu"]),
                         (r["provider_id"], "digitalocean", 3.39, "nyc2", NOW + 3600, "H100"))
        self.assertIn("lost track", notes[-1])
        self.assertNotIn(foreign, [x["provider_id"] for x in self.saved.values()])
        self.assertEqual(p.adopt(), [])                       # known now
        rows = p.lpc_droplets()
        self.assertEqual(sorted(x["owner"] for x in rows), [OWNER, OTHER])

    def test_adopt_degrades(self):
        p = self.p(known_ids=lambda: 1 / 0)
        self.rent(p)
        self.assertIn("adopt skipped", p.adopt()[0])
        self.fake.fail("list", times=None, status=503)
        self.assertIn("list failed", self.p().adopt()[0])


class TestErrorsAndKeys(Base):
    def test_ready_and_no_token(self):
        self.assertEqual(self.p().ready(), (True, ""))
        p = self.p(key=lambda: None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn(D.KEY_ENV, why)
        with self.assertRaises(D.DigitalOceanError) as cm:
            p.offers("H100")
        self.assertEqual(cm.exception.code, 5)

    def test_env_names(self):
        old = {n: os.environ.pop(n, None) for n in D.KEY_ENVS}
        try:
            self.assertIsNone(D.env_key())
            os.environ["DIGITALOCEAN_ACCESS_TOKEN"] = "a"
            self.assertEqual(D.env_key(), "a")
            os.environ[D.KEY_ENV] = "b"
            self.assertEqual(D.env_key(), "b")
        finally:
            for n, v in old.items():
                os.environ.pop(n, None)
                if v is not None:
                    os.environ[n] = v

    def test_bad_token_is_forbidden(self):
        with self.assertRaises(D.DigitalOceanError) as cm:
            self.p(key=lambda: "wrong").offers("H100")
        self.assertEqual((cm.exception.code, cm.exception.http), (3, 401))

    def test_unreachable_is_network(self):
        with self.assertRaises(D.DigitalOceanError) as cm:
            self.p(base="http://127.0.0.1:9/v2", timeout=2).offers("H100")
        self.assertEqual(cm.exception.code, 12)
        self.assertIn("does not answer", str(cm.exception))

    def test_https_only(self):
        p = self.p(base="http://api.example.com/v2")
        self.assertFalse(p.ready()[0])
        with self.assertRaises(D.DigitalOceanError) as cm:
            p.offers("H100")
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_429_retried_on_get(self):
        slept = []
        p = self.p(sleep=slept.append)
        self.fake.fail("offers", times=2, status=429)
        self.assertTrue(p.offers("H100"))
        self.assertEqual(len(slept), 2)
        self.fake.fail("offers", times=3, status=503)
        with self.assertRaises(D.DigitalOceanError) as cm:
            p.offers("H100")
        self.assertEqual(cm.exception.code, 12)

    def test_token_never_in_text(self):
        p = self.p()
        r, _ = self.rent(p)
        self.assertNoKey(repr(p), vars(p), self.saved, self.events)
        for op, fn in (("offers", lambda: p.offers("any")), ("get", lambda: p.poll(r))):
            self.fake.fail(op, times=None, status=500, echo_auth=True)
            with self.assertRaises(LpError) as cm:
                fn()
            self.assertNoKey(cm.exception, cm.exception.__context__)
            self.fake.clear_faults()

    def test_escape_codes_scrubbed(self):
        p = self.p()
        self.fake.fail("offers", times=None, status=400, message="\x1b]0;pwned\x07bad\x1b[2J")
        with self.assertRaises(D.DigitalOceanError) as cm:
            p.offers("any")
        self.assertNotIn("\x1b", str(cm.exception))

    def test_odd_shapes(self):
        p = self.p()
        real = self.dialect.handle
        self.dialect.handle = lambda *a: (200, {"sizes": {"not": "a list"}})
        with self.assertRaises(D.DigitalOceanError):
            p.offers("any")
        self.dialect.handle = lambda *a: (200, {"droplet": [1]})
        with self.assertRaises(D.DigitalOceanError):
            p.poll({"provider_id": "1"})
        self.dialect.handle = real

    def test_guard_note_and_spec(self):
        t = D.guard_note(30, "14:00", 2)
        self.assertIn("still bills", t)
        self.assertIn("Idle auto-stop (30 min)", t)
        self.assertEqual(D.CONNECT_SPEC["name"], "DIGITALOCEAN_TOKEN")
        self.assertEqual(D.CONNECT_SPEC["hosts"], ["api.digitalocean.com"])
        self.assertFalse(D.DigitalOceanRental.box_guard)
        for m in ("ready", "offers", "rent", "poll", "stop", "gone", "after_ssh", "adopt", "sweep", "status", "power_off"):
            self.assertTrue(callable(getattr(D.DigitalOceanRental, m)), m)


class TestEndToEnd(Base):
    def env(self, **kw):
        home = tempfile.mkdtemp(prefix="lpc-do-e2e-")
        self.addCleanup(shutil.rmtree, home, True)
        e = {k: v for k, v in os.environ.items() if k not in D.KEY_ENVS}
        e.update(PYTHONPATH=ROOT, LP_HOME=home, no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost",
                 LP_GPUPROV_DIGITALOCEAN_BASE=self.fake.root_url + "/v2")
        e.update(kw)
        return e

    def test_real_module_rent_poll_stop_and_daily_cap(self):
        script = r'''
import json, sys
from lp.gpuprov.digitalocean import DigitalOceanRental
from lp.machine import store
from lp.util import LpError
p = DigitalOceanRental(sleep=lambda s: None, save=store.save)
ok, why = p.ready()
offers = p.offers("any", disk_gb=30, limit=5)
rec = {"id": store.new_id("gpu")}
p.rent(rec, offers[0], sys.argv[1], {"hours": 1, "max_price": 2})
states = [p.poll(rec)["state"] for _ in range(3)]
saved = store.load(rec["id"])
p.stop(rec)
try:
    p.rent({"id": store.new_id("gpu")}, offers[0], sys.argv[1], {"hours": 400, "max_price": 2})
    refused = None
except LpError as e:
    refused = [e.code, str(e)]
print(json.dumps({"ready": ok, "offers": [o["id"] for o in offers], "provider_id": rec["provider_id"],
                  "states": states, "gone": p.gone(rec), "owner": store.owner_id(), "label": rec["label"],
                  "saved_pid": saved.get("provider_id"), "refused": refused}))
'''
        r = subprocess.run([sys.executable, "-c", script, PUB], env=self.env(DIGITALOCEAN_TOKEN=KEY), capture_output=True,
                           text=True, timeout=90, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ready"])
        self.assertEqual(out["offers"][0], "gpu-4000adax1-20gb")
        self.assertEqual(out["states"], ["loading", "running", "running"])
        self.assertTrue(out["gone"])
        self.assertEqual(out["saved_pid"], out["provider_id"])
        self.assertTrue(out["label"].startswith("lpc-gpu-") and (".o%s.d" % out["owner"]) in out["label"], out["label"])
        self.assertEqual(out["refused"][0], 4)
        self.assertEqual(len(self.creates()), 1)          # the refused rent never created a droplet
        self.assertIn("gpu-h100x8-640gb", r.stderr)       # the skipped size is said on stderr
        self.assertNoKey(r.stdout, r.stderr)

    def test_read_only_command(self):
        cmd = [sys.executable, "-m", "lp.gpuprov.digitalocean"]
        r = subprocess.run(cmd + ["offers", "H100", "--json"], env=self.env(DIGITALOCEAN_TOKEN=KEY), capture_output=True,
                           text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual([o["id"] for o in d["offers"]], ["gpu-h100x1-80gb"])
        self.assertTrue(any("gpu-h100x8-640gb" in n for n in d["notes"]))
        r = subprocess.run(cmd + ["sizes"], env=self.env(DIGITALOCEAN_ACCESS_TOKEN=KEY), capture_output=True, text=True,
                           timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gpu-mi300x1-192gb", r.stdout)
        self.assertNotIn("s-1vcpu", r.stdout)
        r = subprocess.run(cmd + ["ls", "--json"], env=self.env(DIGITALOCEAN_TOKEN=KEY), capture_output=True, text=True,
                           timeout=60, cwd=ROOT)
        self.assertEqual((r.returncode, json.loads(r.stdout)["droplets"]), (0, []))
        r = subprocess.run(cmd + ["ready", "--json"], env=self.env(), capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 5)
        self.assertFalse(json.loads(r.stdout)["ok"])
        r = subprocess.run(cmd + ["offers", "--json"], env=self.env(DIGITALOCEAN_TOKEN="wrong"), capture_output=True,
                           text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 3)
        r = subprocess.run(cmd + ["offers"], env=self.env(DIGITALOCEAN_TOKEN=KEY, LP_GPUPROV_DIGITALOCEAN_BASE="http://127.0.0.1:9/v2"),
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 12)
        self.assertIn("does not answer", r.stdout)
        r = subprocess.run(cmd + ["bogus"], env=self.env(), capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 2)
        for out in (r.stdout, r.stderr):
            self.assertNoKey(out)


if __name__ == "__main__":
    unittest.main()
