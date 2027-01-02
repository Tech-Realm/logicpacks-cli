"""lp.gpuprov.shadeform against the gpukit fake rental server speaking Shadeform's wire format (tests/gpukit/shadeform_fake.py).
No real Shadeform call, no rental, no spend; stdlib only.

Covers: every gpukit conformance scenario; offers across clouds, cheapest first, cloud shown, GPU filter, no-capacity
note, container-only types skipped; rent picks the cheapest offer and sends its cloud/region/type; the offer gone between
offers() and rent() (and sold out) is OfferTaken (M5's class too) with no box and no provider_id; create stuck pending ->
deleted at the boot deadline (poll and sweep), error state deleted; rental deadline sweep (own at once, other computer's
after grace); delete idempotent (twice, 404, already deleting, no id); a create whose answer was lost is found by name;
spend guard and save hook before anything is created; https-only base; key only in the X-API-KEY header and never in
errors; the read-only CLI (python -m lp.gpuprov.shadeform offers) run as a real subprocess.
"""
import json
import os
import subprocess
import sys
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from lp.gpuprov import shadeform as S  # noqa: E402
from lp.util import LpError  # noqa: E402
from gpukit import conformance as K  # noqa: E402
from gpukit.fakerental import FakeRentalServer, contains_key  # noqa: E402
from gpukit.shadeform_fake import ShadeformDialect, kit_adapter, make  # noqa: E402

PUB = K.PUB
OPTS = {"max_price": 5.0, "hours": 1.0}
NOW = 1800000000

OFFERS = (
    {"id": "hs-a6000", "gpu": "A6000", "dph": 0.49, "available": True, "region": "canada-1", "vram_gb": 48,
     "cloud": "hyperstack"},
    {"id": "ll-a100", "gpu": "A100 80GB", "dph": 1.29, "available": True, "region": "us-east-1", "vram_gb": 80,
     "cloud": "lambdalabs"},
    {"id": "dc-4090", "gpu": "RTX 4090", "dph": 0.44, "available": True, "region": "fin-01", "vram_gb": 24,
     "cloud": "datacrunch"},
    {"id": "mc-4090", "gpu": "RTX 4090", "dph": 0.35, "available": True, "region": "us-central", "vram_gb": 24,
     "cloud": "massedcompute"},
    {"id": "vu-4090", "gpu": "RTX 4090", "dph": 0.29, "available": False, "region": "us-west", "vram_gb": 24,
     "cloud": "vultr"},
    {"id": "ru-4090", "gpu": "RTX 4090", "dph": 0.25, "available": True, "region": "eu-1", "vram_gb": 24,
     "cloud": "runpod", "deployment_type": "container"},
    {"id": "tiny-disk", "gpu": "RTX 4090", "dph": 0.20, "available": True, "region": "us-2", "vram_gb": 24,
     "cloud": "tinycloud", "storage_gb": 10},
)


_SAVED_PROXY_ENV = {}


def setUpModule():
    for n in ("no_proxy", "NO_PROXY"):
        _SAVED_PROXY_ENV[n] = os.environ.get(n)
        os.environ[n] = ",".join(x for x in (os.environ.get(n), "127.0.0.1,localhost") if x)


def tearDownModule():
    """put no_proxy back: a unittest run shares os.environ with every later test"""
    for n, old in _SAVED_PROXY_ENV.items():
        if old is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = old


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    offers = OFFERS

    def setUp(self):
        self.key = K.new_key()
        self.dialect = ShadeformDialect()
        self.fake = FakeRentalServer(key=self.key, dialect=self.dialect, offers=self.offers).start()
        self.addCleanup(self.fake.stop)
        self.env = K.KitEnv(self.key, self.fake.base_url)
        self.clock = Clock()
        self.logs = []

    def prov(self, **kw):
        args = dict(now=self.clock, log=self.logs.append)
        args.update(kw)
        return make(self.env, **args)

    def rec(self, rid="gpu-t1"):
        r = {"id": rid, "lpc": True, "state": "creating", "created": self.clock.t, "deadline": self.clock.t + 3600,
             "max_hours": 1.0}
        self.env.save(r)
        return r

    def creates(self):
        return [r for r in self.fake.requests if r["method"] == "POST" and r["path"].endswith("/instances/create")]


class Conformance(unittest.TestCase):
    def test_every_gpukit_scenario(self):
        key = K.new_key()
        with kit_adapter(key) as (factory, fake):
            report = K.run_conformance(factory, fake, raise_on_fail=False)
        self.assertTrue(report.ok, str(report))
        self.assertEqual(len([r for r in report.results if not r.skipped]), len(K.SCENARIOS))


class Offers(Base):
    def test_cheapest_first_across_clouds_with_cloud_named(self):
        p = self.prov()
        got = p.offers("any", disk_gb=30, limit=10)
        self.assertEqual([o["id"] for o in got], ["massedcompute/RTX4090", "datacrunch/RTX4090", "hyperstack/A6000",
                                                  "lambdalabs/A100_80GB"])
        self.assertEqual([o["dph"] for o in got], sorted(o["dph"] for o in got))
        top = got[0]
        self.assertEqual(top["cloud"], "massedcompute")
        self.assertIn("massedcompute", top["where"])
        self.assertEqual((top["region"], top["shade_instance_type"], top["provider"]), ("us-central", "RTX4090", "shadeform"))
        self.assertTrue(any("vultr" in n and "no free region" in n for n in p.notes), p.notes)
        self.assertTrue(any("runpod" in n and "container" in n for n in p.notes), p.notes)
        self.assertNotIn("tinycloud/RTX4090", [o["id"] for o in got])         # 10 GB disk < 30 asked
        self.assertIn("tinycloud/RTX4090", [o["id"] for o in p.offers("any", disk_gb=5, limit=10)])

    def test_gpu_filter_and_limit(self):
        p = self.prov()
        self.assertEqual({o["cloud"] for o in p.offers("RTX4090", limit=10)}, {"massedcompute", "datacrunch"})
        self.assertEqual([o["id"] for o in p.offers("A100", limit=10)], ["lambdalabs/A100_80GB"])
        self.assertEqual([o["id"] for o in p.offers("A100 80GB", limit=10)], ["lambdalabs/A100_80GB"])
        self.assertEqual(p.offers("A10", limit=10), [])                       # A10 is not A100
        self.assertEqual(len(p.offers("any", limit=2)), 2)

    def test_matcher(self):
        self.assertTrue(S.gpu_matches("H100 80GB", "H100_80G"))
        self.assertTrue(S.gpu_matches("rtx4090", "RTX 4090"))
        self.assertFalse(S.gpu_matches("A10", "A100_80G"))
        self.assertFalse(S.gpu_matches("", "A100"))


class Rent(Base):
    def test_rent_picks_cheapest_and_sends_its_cloud(self):
        p = self.prov()
        best = p.offers("RTX4090", limit=5)[0]
        r = self.rec()
        p.rent(r, best, PUB, dict(OPTS))
        body = self.creates()[-1]["body"]
        self.assertEqual((body["cloud"], body["region"], body["shade_instance_type"]), ("massedcompute", "us-central", "RTX4090"))
        self.assertTrue(body["shade_cloud"])
        self.assertEqual(S.parse_name(body["name"]), ("gpu-t1", K.OWNER, NOW + 3600, NOW))
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(self.fake.instance(r["provider_id"])["offer_id"], "mc-4090")
        saved = self.env.records["gpu-t1"]
        self.assertEqual((saved["provider_id"], saved["cloud"], saved["boot_deadline"]), (r["provider_id"], "massedcompute",
                                                                                          NOW + S.BOOT_TIMEOUT))
        self.assertEqual(self.logs[-1]["event"], "rent")
        # the same ssh key is reused by content on the next rent
        p.rent(self.rec("gpu-t2"), best, PUB.rsplit(" ", 1)[0] + " other-comment", dict(OPTS))
        self.assertEqual(len(self.dialect.keys), 1)

    def test_offer_gone_between_offers_and_rent(self):
        p = self.prov()
        best = p.offers("RTX4090", limit=5)[0]
        self.fake.model.offers_list = [o for o in self.fake.model.offers_list if o["id"] != "mc-4090"]
        r = self.rec()
        with self.assertRaises(S.OfferTaken) as cm:
            p.rent(r, best, PUB, dict(OPTS))
        self.assertIn("massedcompute", str(cm.exception))
        self.assertFalse(r.get("provider_id"))
        self.assertEqual(self.fake.model.instances, {})
        try:
            from lp.gpurent.providers import OfferTaken as M5Taken
        except Exception:
            M5Taken = None
        if M5Taken is not None:
            self.assertIsInstance(cm.exception, M5Taken)
        # the next offer (another cloud) still rents
        nxt = p.offers("RTX4090", limit=5)[0]
        self.assertEqual(nxt["cloud"], "datacrunch")
        p.rent(self.rec("gpu-t3"), nxt, PUB, dict(OPTS))

    def test_sold_out_is_offer_taken(self):
        p = self.prov()
        best = p.offers("any")[0]
        self.fake.model.sold_out = True
        with self.assertRaises(S.OfferTaken):
            p.rent(self.rec(), best, PUB, dict(OPTS))

    def test_guards_before_create(self):
        best = self.prov().offers("any")[0]
        with self.assertRaises(LpError) as cm:
            make(self.env, save=None, now=self.clock).rent(self.rec(), best, PUB, dict(OPTS))
        self.assertIn("save hook", str(cm.exception))
        with self.assertRaises(LpError):
            self.prov().rent(self.rec(), best, PUB, {"hours": 1})

        def refuse(dph, mp, h):
            raise LpError("offer $%.3f/h is above --max-price $%.3f/h" % (dph, mp), code=4)
        with self.assertRaises(LpError) as cm:
            self.prov(policy_check=refuse).rent(self.rec(), best, PUB, {"max_price": 0.01, "hours": 1})
        self.assertEqual(cm.exception.code, 4)
        self.assertEqual(self.creates(), [])
        self.assertEqual(self.fake.model.instances, {})

    def test_lost_create_answer_is_found_by_name(self):
        p = self.prov()
        best = p.offers("any")[0]
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def flaky(req, timeout=None):
            r = opener.open(req, timeout=timeout)
            if req.full_url.endswith("/instances/create"):
                r.read()
                r.close()
                raise urllib.error.URLError("timed out")
            return r
        p.urlopen = flaky
        r = self.rec()
        p.rent(r, best, PUB, dict(OPTS))
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(len(self.fake.model.instances), 1)


class Lifecycle(Base):
    def rented(self, p, rid="gpu-t1"):
        r = self.rec(rid)
        p.rent(r, p.offers("RTX4090")[0], PUB, dict(OPTS))
        return r

    def test_poll_to_running_gives_ssh(self):
        self.fake.model.boot_polls = 2
        p = self.prov()
        r = self.rented(p)
        self.assertEqual(p.poll(r)["state"], "loading")
        st = p.poll(r)
        while st["state"] == "loading":
            st = p.poll(r)
        self.assertEqual(st["state"], "running")
        inst = self.fake.instance(r["provider_id"])
        self.assertEqual(st["conn"], {"host": inst["conn"]["host"], "port": inst["conn"]["port"], "user": "root"})

    def test_create_stuck_pending_is_deleted_at_the_boot_deadline(self):
        self.fake.model.boot_polls = 10 ** 6            # never leaves pending
        p = self.prov()
        r = self.rented(p)
        self.clock.t += S.BOOT_TIMEOUT - 1
        self.assertEqual(p.poll(r)["state"], "loading")
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.clock.t += 2
        st = p.poll(r)
        self.assertEqual(st["state"], "gone")
        self.assertIn("deleted it", st["msg"])
        self.assertFalse(self.fake.listed(r["provider_id"]))
        self.assertEqual(r["end_reason"], "boot-timeout")
        self.assertTrue(any(e.get("event") == "boot-stop" for e in self.logs))

    def test_stuck_pending_delete_refused_raises(self):
        self.fake.model.boot_polls = 10 ** 6
        p = self.prov()
        r = self.rented(p)
        self.clock.t += S.BOOT_TIMEOUT + 1
        self.fake.fail("destroy", times=None, status=500)
        with self.assertRaises(LpError) as cm:
            p.poll(r)
        self.assertIn("lpc gpu stop", str(cm.exception))

    def test_error_state_is_deleted(self):
        p = self.prov()
        r = self.rented(p)
        self.dialect.force_status[r["provider_id"]] = "error"
        st = p.poll(r)
        self.assertEqual(st["state"], "gone")
        self.assertFalse(self.fake.listed(r["provider_id"]))

    def test_sweep_stuck_pending_and_past_deadline(self):
        self.fake.model.boot_polls = 10 ** 6
        p = self.prov()
        stuck = self.rented(p, "gpu-stuck")
        self.clock.t += S.BOOT_TIMEOUT + 1
        notes = p.sweep()
        self.assertTrue(any("gpu-stuck" in n and "boot timeout" in n for n in notes), notes)
        self.assertEqual(self.fake.instance(stuck["provider_id"])["destroy_reads"], 0)

    def test_sweep_deadline_own_now_other_after_grace(self):
        self.fake.model.boot_polls = 0
        p = self.prov()
        mine = self.rented(p, "gpu-mine")
        other = self.fake.seed(S.make_name({"id": "gpu-far", "deadline": NOW + 3600, "created": NOW}, K.FOREIGN_OWNER))
        unrelated = self.fake.seed("my-own-dev-box")
        self.clock.t = NOW + 3601
        notes = p.sweep()
        self.assertTrue(any("gpu-mine" in n and "past its deadline" in n for n in notes), notes)
        self.assertIsNotNone(self.fake.instance(mine["provider_id"])["destroy_reads"])
        self.assertIsNone(self.fake.instance(other)["destroy_reads"])
        self.clock.t = NOW + 3601 + S.DEADLINE_GRACE
        p.sweep()
        self.assertIsNotNone(self.fake.instance(other)["destroy_reads"])
        self.assertIsNone(self.fake.instance(unrelated)["destroy_reads"])

    def test_delete_is_idempotent(self):
        self.fake.model.gone_after = 1
        p = self.prov()
        r = self.rented(p)
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))
        p.stop(r)                                      # 404 on delete: fine
        self.assertTrue(p.gone(r))
        self.assertFalse(p._delete(r["provider_id"]))
        p.stop({"id": "x"})                            # no provider id: nothing to do
        r2 = self.rented(p, "gpu-t2")
        self.fake.model.destroy(r2["provider_id"])     # already deleting on Shadeform's side
        p.stop(r2)
        self.assertFalse(self.fake.listed(r2["provider_id"]))
        deletes = [q for q in self.fake.requests if q["path"].endswith("/delete")]
        self.assertGreaterEqual(len(deletes), 3)

    def test_adopt_lost_box(self):
        p = self.prov()
        r = self.rented(p, "gpu-lost")
        self.env.forget()
        notes = p.adopt()
        self.assertTrue(any("gpu-lost" in n for n in notes), notes)
        a = self.env.records["gpu-lost"]
        self.assertEqual((a["provider_id"], a["cloud"], a["dph"], a["deadline"]), (r["provider_id"], "massedcompute", 0.35,
                                                                                    NOW + 3600))


class Safety(Base):
    def test_key_only_in_header_and_scrubbed(self):
        p = self.prov()
        r = self.rec()
        p.rent(r, p.offers("any")[0], PUB, dict(OPTS))
        self.assertTrue(all(q["authed"] for q in self.fake.requests))
        self.assertEqual(self.fake.key_in_url, [])
        self.assertEqual(self.fake.key_in_body, [])
        self.fake.fail("offers", times=1, status=500, echo_auth=True)
        with self.assertRaises(S.ShadeformError) as cm:
            p.offers("any")
        self.assertFalse(contains_key(str(cm.exception), self.key))
        self.assertNotIn(self.key, repr(p))

    def test_no_key_and_https_only(self):
        ok, why = make(K.KitEnv(None, self.fake.base_url)).ready()
        self.assertFalse(ok)
        self.assertIn("SHADEFORM_API_KEY", why)
        p = make(self.env, base="http://api.example.com/v1")
        self.assertFalse(p.ready()[0])
        with self.assertRaises(S.ShadeformError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(self.fake.requests, [])

    def test_bad_key_and_down(self):
        p = make(K.KitEnv("wrong-" + K.new_key(), self.fake.base_url))
        with self.assertRaises(S.ShadeformError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.http, 401)
        down = make(self.env, base="http://127.0.0.1:9/v1", timeout=2)
        with self.assertRaises(S.ShadeformError) as cm:
            down.offers("any")
        self.assertIn("does not answer", str(cm.exception))

    def test_odd_shapes(self):
        p = self.prov()
        p._call = lambda m, path, body=None: {"instance_types": {"not": "a list"}}
        with self.assertRaises(S.ShadeformError):
            p.offers("any")
        p._call = lambda m, path, body=None: {"instance_types": [{"cloud": "x", "shade_instance_type": "A100",
                                                                  "hourly_price": "lots", "availability": "nope"}, 3]}
        self.assertEqual(p.offers("any"), [])


class CliSubprocess(Base):
    def run_cli(self, *args, key=True):
        env = {k: v for k, v in os.environ.items() if k != S.KEY_ENV}
        env.update({S.BASE_ENV: self.fake.base_url, "PYTHONPATH": ROOT})
        if key:
            env[S.KEY_ENV] = self.key
        return subprocess.run([sys.executable, "-m", "lp.gpuprov.shadeform"] + list(args), capture_output=True, text=True,
                              env=env, cwd=ROOT, timeout=60)

    def test_offers_json(self):
        r = self.run_cli("offers", "RTX4090", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertTrue(d["ok"])
        self.assertEqual([o["cloud"] for o in d["offers"]], ["massedcompute", "datacrunch"])
        self.assertFalse(contains_key(r.stdout + r.stderr, self.key))
        self.assertEqual(self.creates(), [])            # read-only

    def test_offers_text_no_key_and_refused(self):
        r = self.run_cli("offers")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("massedcompute", r.stdout)
        r = self.run_cli("offers", "--json", key=False)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["error"], "no_key")
        self.fake.fail("offers", times=None, status=500, echo_auth=True)
        r = self.run_cli("offers", "--json")
        self.assertEqual(r.returncode, 12)
        self.assertFalse(contains_key(r.stdout + r.stderr, self.key))


if __name__ == "__main__":
    unittest.main()
