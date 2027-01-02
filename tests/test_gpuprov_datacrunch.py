"""lp.gpuprov.datacrunch against the gpukit DataCrunch fake (tests/gpukit/gpukit_datacrunch.py): no real API, no spend.

Covers: the whole gpukit conformance run; OAuth2 client credentials, token reuse, proactive refresh before expiry,
refresh refused -> client credentials again, server-side expiry (401) -> one refresh + retry, bad secret -> code 3;
secret and tokens scrubbed from every error (also an echoed token request body); instance types, availability,
price_hr, on-demand / spot / both markets, all-in $/h with the OS volume, no-capacity note; the deploy body (hostname,
owner+deadline description, location, image, ssh key reused by content, spot contract and on_spot_discontinue);
spend guard with the account balance as credit, refusal rents nothing, no save hook / opts refuse, sold out ->
M5's OfferTaken; stop deletes the OS volume permanently and waits until the box is gone; sweep past deadline; adopt only
this computer's boxes; https-only base and refused redirects; and two real processes: the read-only CLI (--json,
exit codes 0/9/12/13) and a full rent/poll/stop with the real lp.machine spend guard and ledger under a temp LP_HOME.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from gpukit.conformance import new_key, run_conformance  # noqa: E402
from gpukit.fakerental import RentalModel  # noqa: E402
from gpukit.gpukit_datacrunch import CLIENT_ID, DataCrunchFake, kit_adapter  # noqa: E402
from lp.gpuprov import datacrunch as D  # noqa: E402
from lp.util import LpError  # noqa: E402

OWNER = "0123456789ab"
OTHER = "fedcba987654"
NOW = 1800000000
OPTS = {"max_price": 5.0, "hours": 1}
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly000000000000000000000 lpc@test"
OFFERS = (
    {"id": "1H100.80S.30V", "gpu": "H100 SXM5 80GB", "dph": 2.19, "available": True, "region": "FIN-01", "vram_gb": 80},
    {"id": "1A100.40S.22V", "gpu": "A100 SXM4 40GB", "dph": 0.99, "available": True, "region": "FIN-02", "vram_gb": 40},
    {"id": "1RTX6000ADA.10V", "gpu": "RTX 6000 Ada 48GB", "dph": 0.79, "available": True, "region": "FIN-01",
     "vram_gb": 48},
    {"id": "1V100.6V", "gpu": "Tesla V100 16GB", "dph": 0.39, "available": False, "region": "FIN-03", "vram_gb": 16},
)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.key = new_key()
        self.fake = DataCrunchFake(key=self.key, model=RentalModel(offers=OFFERS, boot_polls=1, gone_after=1)).start()
        self.addCleanup(self.fake.stop)
        self.dialect = self.fake.dialect
        self.saved, self.said, self.logged, self.checks = [], [], [], []
        self.clock = Clock()

    def prov(self, **kw):
        kw.setdefault("creds", lambda: (CLIENT_ID, self.key))
        kw.setdefault("base", self.fake.base_url)
        kw.setdefault("save", lambda r: self.saved.append(dict(r)))
        kw.setdefault("say", self.said.append)
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("clock", self.clock)
        kw.setdefault("owner", lambda: OWNER)
        kw.setdefault("now", lambda: NOW)
        kw.setdefault("known_ids", lambda: [])
        kw.setdefault("log", self.logged.append)
        kw.setdefault("policy_check", lambda dph, mp, h, credit=None: self.checks.append((dph, mp, h, credit)) or {"ok": 1})
        kw.setdefault("stop_timeout", 5)
        kw.setdefault("stop_step", 0)
        return D.DataCrunchRental(**kw)

    def assertClean(self, p, *texts):
        bad = [self.key] + [t for t in list(self.dialect.tokens) + list(self.dialect.refresh)]
        for t in texts:
            for b in bad:
                self.assertNotIn(b, str(t))

    def calls(self, method=None, path=None):
        return [r for r in self.fake.requests if (method is None or r["method"] == method)
                and (path is None or r["path"].split("?")[0] == path)]

    def rent(self, p, gpu="any", rec_id="gpu-t1", **opts):
        offer = p.offers(gpu)[0]
        rec = {"id": rec_id}
        p.rent(rec, offer, PUB, dict(OPTS, **opts))
        return rec, offer


class TestConformance(unittest.TestCase):
    def test_gpukit_conformance(self):
        with kit_adapter(new_key()) as (factory, fake):
            report = run_conformance(factory, fake)
        self.assertTrue(report.ok, str(report))
        self.assertEqual(len(report.results), 16, str(report))


class TestToken(Base):
    def test_client_credentials_then_reuse(self):
        p = self.prov()
        p.instance_types()
        p.availability()
        p.instance_types()
        self.assertEqual(self.dialect.grants, ["client_credentials"])
        self.assertEqual(p.token_grants, ["client_credentials"])
        tok = [r for r in self.calls("POST", "/oauth2/token")]
        self.assertEqual(len(tok), 1)
        self.assertEqual(tok[0]["body"]["client_secret"], "<KEY>")      # the secret only ever goes here
        others = [r for r in self.fake.requests if r["path"] != "/oauth2/token"]
        self.assertTrue(others and all(r["authed"] for r in others))
        self.assertFalse(self.fake.key_in_url)
        self.assertNotIn("<KEY>", json.dumps([r["body"] for r in others]))

    def test_refresh_before_expiry(self):
        p = self.prov()
        p.instance_types()
        self.clock.t += 3600 - 30            # inside the early-refresh window (TOKEN_SKEW)
        p.instance_types()
        self.assertEqual(self.dialect.grants, ["client_credentials", "refresh_token"])
        self.clock.t += 100
        p.instance_types()
        self.assertEqual(self.dialect.grants, ["client_credentials", "refresh_token"])   # fresh token reused

    def test_short_ttl_still_reused(self):
        self.dialect.token_ttl = 20          # shorter than TOKEN_SKEW: refresh at 3/4 of it, not on every call
        p = self.prov()
        p.instance_types()
        self.clock.t += 10
        p.instance_types()
        self.assertEqual(self.dialect.grants, ["client_credentials"])
        self.clock.t += 6
        p.instance_types()
        self.assertEqual(self.dialect.grants, ["client_credentials", "refresh_token"])

    def test_refresh_refused_falls_back_to_client_credentials(self):
        p = self.prov()
        p.instance_types()
        self.dialect.refresh_ok = False
        self.clock.t += 4000
        self.assertTrue(p.instance_types())
        self.assertEqual(self.dialect.grants, ["client_credentials", "client_credentials"])
        self.assertEqual(p.token_grants, ["client_credentials", "client_credentials"])

    def test_server_side_expiry_retries_once(self):
        p = self.prov()
        p.instance_types()
        self.dialect.expire_all()            # the adapter still thinks its token is good
        self.assertTrue(p.instance_types())
        self.assertEqual(self.dialect.grants, ["client_credentials", "refresh_token"])
        self.assertEqual(self.dialect.rejected, 1)

    def test_rent_survives_expiry_mid_way(self):
        p = self.prov()
        offer = p.offers("H100")[0]
        self.dialect.expire_all()
        rec = {"id": "gpu-exp"}
        p.rent(rec, offer, PUB, dict(OPTS))
        self.assertTrue(self.fake.listed(rec["provider_id"]))
        self.assertEqual(len(self.calls("POST", "/instances")), 1)      # the 401 happened before, no double deploy

    def test_bad_secret_is_forbidden_and_clean(self):
        p = self.prov(creds=lambda: (CLIENT_ID, "wrong-" + self.key))
        self.dialect.echo_token_body = True
        with self.assertRaises(D.DataCrunchError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.code, D.FORBIDDEN)
        self.assertIn("refused the API client", str(cm.exception))
        self.assertNotIn("wrong-", str(cm.exception))
        self.assertClean(p, cm.exception, repr(cm.exception))

    def test_echoed_refresh_body_scrubbed(self):
        p = self.prov()
        p.instance_types()
        old_refresh = p._tok["refresh"]
        self.dialect.refresh_ok = False
        self.dialect.echo_token_body = True
        self.fake.fail("offers", times=1, status=500, echo_auth=True)
        self.clock.t += 4000
        with self.assertRaises(D.DataCrunchError) as cm:
            p.instance_types()
        self.assertNotIn(old_refresh, str(cm.exception))
        self.assertClean(p, cm.exception)

    def test_no_creds(self):
        p = self.prov(creds=lambda: None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("lpc connect datacrunch", why)
        with self.assertRaises(D.DataCrunchError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.code, D.NO_KEY)
        self.assertFalse(self.fake.requests)

    def test_key_form_and_env(self):
        p = self.prov(creds=None, key=lambda: "%s:%s" % (CLIENT_ID, self.key))
        self.assertTrue(p.offers("any"))
        old = {k: os.environ.get(k) for k in D.ENV_ID + D.ENV_SECRET}
        try:
            for k in old:
                os.environ.pop(k, None)
            os.environ["VERDA_CLIENT_ID"] = CLIENT_ID
            os.environ["DATACRUNCH_CLIENT_SECRET"] = self.key
            self.assertEqual(self.prov(creds=None).ready(), (True, ""))
            self.assertTrue(self.prov(creds=None).offers("any"))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_repr_and_attributes_hold_no_secret(self):
        p = self.prov()
        p.instance_types()
        self.assertClean(p, repr(p), p.notes, p.token_grants)
        self.assertNotIn(self.key, json.dumps({k: v for k, v in vars(p).items() if isinstance(v, (str, int, list))}))


class TestCatalogue(Base):
    def test_types_availability_price(self):
        p = self.prov()
        types = {t["instance_type"]: t for t in p.instance_types()}
        self.assertEqual(types["1H100.80S.30V"]["dph"], 2.19)
        self.assertEqual(types["1H100.80S.30V"]["vram_gb"], 80)
        self.assertEqual(p.availability(), {"1H100.80S.30V": ["FIN-01"], "1RTX6000ADA.10V": ["FIN-01"],
                                            "1A100.40S.22V": ["FIN-02"]})
        self.assertEqual(p.price_hr("1A100.40S.22V"), 0.99)
        self.assertAlmostEqual(p.price_hr("1A100.40S.22V", spot=True), 0.495)
        self.assertIsNone(p.price_hr("nope"))
        q = self.calls("GET", "/instance-availability")
        self.assertIn("isSpot=false", q[0]["query"])

    def test_offers_ondemand_all_in(self):
        p = self.prov()
        offers = p.offers("any", disk_gb=100)
        self.assertEqual([o["instance_type"] for o in offers], ["1RTX6000ADA.10V", "1A100.40S.22V", "1H100.80S.30V"])
        o = offers[0]
        disk = round(0.20 * 100 / 730.0, 4)
        self.assertEqual(o["disk_dph"], disk)
        self.assertAlmostEqual(o["dph"], 0.79 + disk)
        self.assertEqual((o["id"], o["location"], o["spot"], o["market"]), ("1RTX6000ADA.10V@FIN-01", "FIN-01", False,
                                                                             "ondemand"))
        self.assertIn("1V100.6V", " ".join(p.notes))          # no capacity: said, not silent
        self.assertEqual(self.said, p.notes)

    def test_offers_spot_and_both(self):
        p = self.prov(market="spot")
        offers = p.offers("A100")
        self.assertEqual(len(offers), 1)
        self.assertTrue(offers[0]["spot"])
        self.assertTrue(offers[0]["id"].endswith(":spot"))
        self.assertIn("discontinue", offers[0]["note"])
        self.assertIn("isSpot=true", self.calls("GET", "/instance-availability")[0]["query"])
        both = self.prov(market="both").offers("A100")
        self.assertEqual([o["spot"] for o in both], [True, False])     # cheapest first
        with self.assertRaises(LpError):
            self.prov(market="cheap")

    def test_gpu_filter(self):
        p = self.prov()
        self.assertEqual([o["instance_type"] for o in p.offers("H100")], ["1H100.80S.30V"])
        self.assertEqual([o["instance_type"] for o in p.offers("A100 40GB")], ["1A100.40S.22V"])
        self.assertEqual(p.offers("A10"), [])
        self.assertEqual([o["instance_type"] for o in p.offers("RTX 6000")], ["1RTX6000ADA.10V"])
        self.assertTrue(D.gpu_matches("RTX4090", "1x RTX 4090"))
        self.assertFalse(D.gpu_matches("A100", "1x A1000"))
        self.assertTrue(D.gpu_matches("V100", "1x Tesla V100 16GB"))


class TestRent(Base):
    def test_deploy_body_and_lifecycle(self):
        p = self.prov()
        rec, offer = self.rent(p, "H100", rec_id="gpu-abc")
        body = self.calls("POST", "/instances")[0]["body"]
        self.assertEqual(body["instance_type"], "1H100.80S.30V")
        self.assertEqual(body["location_code"], "FIN-01")
        self.assertEqual(body["image"], D.DEFAULT_IMAGE)
        self.assertFalse(body["is_spot"])
        self.assertNotIn("contract", body)
        self.assertEqual(body["hostname"], "lpc-gpu-abc")
        self.assertEqual(body["description"], "lpc-gpu-abc.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW))
        self.assertEqual(body["os_volume"], {"name": "lpc-gpu-abc-os", "size": 30})
        self.assertEqual(body["ssh_key_ids"], ["k-1"])
        self.assertEqual(self.dialect.keys[0]["key"], " ".join(PUB.split()[:2]))
        self.assertEqual(self.checks, [(offer["dph"], 5.0, 1.0, 100.0)])     # balance went to the guard as credit
        self.assertEqual(self.saved[0].get("provider_id"), None)              # saved before deploy
        self.assertEqual(self.saved[-1]["provider_id"], rec["provider_id"])
        self.assertEqual(self.logged[0]["event"], "rent")
        self.assertEqual(p.poll(rec)["state"], "loading")
        st = p.poll(rec)
        self.assertEqual(st["state"], "running")
        self.assertEqual(st["conn"], {"host": "127.0.0.1", "port": 22, "user": "root"})
        s = p.status(rec)
        self.assertEqual((s["status"], s["instance_type"], s["location"], s["spot"]), ("running", "1H100.80S.30V",
                                                                                     "FIN-01", False))
        self.assertFalse(p.gone(rec))
        p.stop(rec)
        self.assertTrue(p.gone(rec))
        self.assertFalse(self.fake.listed(rec["provider_id"]))
        put = self.calls("PUT", "/instances")[0]["body"]
        self.assertEqual(put, {"id": [rec["provider_id"]], "action": "delete", "volume_ids": ["vol-" + rec["provider_id"]],
                               "delete_permanently": True})
        self.assertEqual(self.dialect.deleted_volumes, ["vol-" + rec["provider_id"]])
        self.assertIsNone(p.status(rec))
        self.assertEqual(p.poll(rec)["state"], "gone")

    def test_spot_rent(self):
        p = self.prov(market="spot")
        rec, offer = self.rent(p, "A100", rec_id="gpu-spot")
        body = self.calls("POST", "/instances")[0]["body"]
        self.assertTrue(body["is_spot"])
        self.assertEqual(body["contract"], "SPOT")
        self.assertEqual(body["os_volume"]["on_spot_discontinue"], "delete_permanently")
        self.assertTrue(rec["spot"])
        self.assertTrue(self.logged[0]["spot"])

    def test_ssh_key_reused_by_content(self):
        p = self.prov()
        self.rent(p, rec_id="gpu-a")
        p.rent({"id": "gpu-b"}, p.offers("any")[0], PUB.replace("lpc@test", "other comment"), dict(OPTS))
        self.assertEqual(len(self.dialect.keys), 1)
        self.assertEqual(len(self.calls("POST", "/sshkeys")), 1)

    def test_key_name_taken_by_other_key(self):
        self.dialect.keys.append({"id": "k-x", "name": "lpc-gpu-a", "key": "ssh-ed25519 AAAAotherkey"})
        p = self.prov()
        self.rent(p, rec_id="gpu-a")
        self.assertTrue(self.dialect.keys[1]["name"].startswith("lpc-gpu-a-"))

    def test_policy_refusal_rents_nothing(self):
        def refuse(dph, mp, h, credit=None):
            raise LpError("offer above --max-price", code=4)
        p = self.prov(policy_check=refuse)
        with self.assertRaises(LpError) as cm:
            self.rent(p)
        self.assertEqual(cm.exception.code, 4)
        self.assertFalse(self.calls("POST", "/instances"))
        self.assertFalse(self.calls("POST", "/sshkeys"))
        self.assertFalse(self.saved)

    def test_three_argument_policy_still_works(self):
        seen = []
        p = self.prov(policy_check=lambda dph, mp, h: seen.append(dph) or {"ok": 1})
        self.rent(p)
        self.assertEqual(len(seen), 1)

    def test_default_policy_is_the_real_spend_guard(self):
        home = tempfile.mkdtemp(prefix="lpc-dc-pol-")
        self.addCleanup(shutil.rmtree, home, True)
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = home
        try:
            p = self.prov(policy_check=None)
            p._policy = D._default_policy
            offer = p.offers("H100")[0]                       # ~2.20 $/h
            with self.assertRaises(LpError) as cm:
                p.rent({"id": "gpu-over"}, offer, PUB, {"max_price": 1.0, "hours": 1})
            self.assertIn("above --max-price", str(cm.exception))
            with self.assertRaises(LpError) as cm:
                p.rent({"id": "gpu-long"}, offer, PUB, {"max_price": 3.0, "hours": 20})
            self.assertEqual(cm.exception.code, 4)
            self.dialect.balance = 1.0                         # balance below worst case + floor
            with self.assertRaises(LpError) as cm:
                p.rent({"id": "gpu-poor"}, offer, PUB, {"max_price": 3.0, "hours": 1})
            self.assertEqual(cm.exception.code, 4)
            self.assertFalse(self.calls("POST", "/instances"))
            self.dialect.balance = 100.0
            rec = {"id": "gpu-ok"}
            p.rent(rec, offer, PUB, {"max_price": 3.0, "hours": 1})
            self.assertTrue(rec["provider_id"])
        finally:
            if old is None:
                os.environ.pop("LP_HOME", None)
            else:
                os.environ["LP_HOME"] = old

    def test_no_save_and_missing_opts(self):
        p = self.prov(save=None)
        p._save = None
        with self.assertRaises(LpError) as cm:
            p.rent({"id": "x"}, p.offers("any")[0], PUB, dict(OPTS))
        self.assertIn("save hook", str(cm.exception))
        p = self.prov()
        with self.assertRaises(LpError):
            p.rent({"id": "x"}, p.offers("any")[0], PUB, {"hours": 1})
        self.assertFalse(self.calls("POST", "/instances"))

    def test_sold_out_is_m5_offer_taken(self):
        from lp.gpurent.providers import OfferTaken as M5Taken
        p = self.prov()
        offer = p.offers("any")[0]
        self.fake.model.sold_out = True
        rec = {"id": "gpu-so"}
        with self.assertRaises(M5Taken) as cm:
            p.rent(rec, offer, PUB, dict(OPTS))
        self.assertIsInstance(cm.exception, D.OfferTaken)
        self.assertNotIn("provider_id", rec)
        self.assertFalse(self.fake.model.instances)

    def test_insufficient_funds_is_limit(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.fake.fail("create", status=402, message="insufficient_funds")
        with self.assertRaises(D.DataCrunchError) as cm:
            p.rent({"id": "gpu-nf"}, offer, PUB, dict(OPTS))
        self.assertEqual(cm.exception.code, D.LIMIT)

    def test_stop_failure_and_timeout(self):
        p = self.prov()
        rec, _ = self.rent(p)
        self.fake.fail("destroy", times=1, status=500, echo_auth=True)
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("run lpc gpu stop", str(cm.exception))
        self.assertClean(p, cm.exception)
        self.fake.stick(rec["provider_id"])
        t = [0.0]
        p = self.prov(clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + 1), stop_timeout=5)
        with self.assertRaises(LpError) as cm:
            p.stop(rec)
        self.assertIn("still listed", str(cm.exception))

    def test_stop_without_provider_id_is_noop(self):
        self.prov().stop({"id": "x"})
        self.assertFalse(self.fake.requests)


class TestSweepAdopt(Base):
    def test_sweep_past_deadline(self):
        mine_due = self.fake.seed("lpc-gpu-m.o%s.d%d.c%d" % (OWNER, NOW - 10, NOW - 3600))
        mine_ok = self.fake.seed("lpc-gpu-n.o%s.d%d" % (OWNER, NOW + 100))
        other_grace = self.fake.seed("lpc-gpu-o.o%s.d%d" % (OTHER, NOW - 10))
        other_due = self.fake.seed("lpc-gpu-p.o%s.d%d" % (OTHER, NOW - D.DEADLINE_GRACE - 1))
        foreign = self.fake.seed("my-own-box")
        notes = self.prov().sweep()
        self.assertEqual(len(notes), 2, notes)
        deleted = [r["body"]["id"][0] for r in self.calls("PUT", "/instances")]
        self.assertEqual(sorted(deleted), sorted([mine_due, other_due]))
        for pid in (mine_ok, other_grace, foreign):
            self.assertNotIn(pid, deleted)

    def test_adopt_only_mine(self):
        mine = self.fake.seed("lpc-gpu-lost.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW - 60), dph=0.99)
        self.fake.seed("lpc-gpu-theirs.o%s.d%d" % (OTHER, NOW + 3600))
        self.fake.seed("unrelated")
        p = self.prov()
        notes = p.adopt()
        self.assertEqual([r["provider_id"] for r in p.adopted], [mine])
        r = self.saved[0]
        self.assertEqual((r["id"], r["deadline"], r["created"], r["dph"], r["provider"]),
                         ("gpu-lost", NOW + 3600, NOW - 60, 0.99, "datacrunch"))
        self.assertTrue(any("lost track" in n for n in notes))
        p2 = self.prov(known_ids=lambda: [mine])
        self.assertEqual(p2.adopt(), [])

    def test_adopt_list_failure(self):
        self.fake.fail("list", times=None, status=503)
        notes = self.prov().adopt()
        self.assertTrue(notes and "list failed" in notes[0])


class TestTransport(Base):
    def test_https_only(self):
        p = self.prov(base="http://example.com/v1")
        self.assertFalse(p.ready()[0])
        with self.assertRaises(D.DataCrunchError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.code, D.USAGE)

    def test_unreachable(self):
        p = self.prov(base="http://127.0.0.1:9/v1")
        p.timeout = 2
        with self.assertRaises(D.DataCrunchError) as cm:
            p.offers("any")
        self.assertEqual(cm.exception.code, D.NETWORK)
        self.assertIn("does not answer", str(cm.exception))

    def test_redirect_refused(self):
        hits = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.send_response(307)
                self.send_header("Location", "http://127.0.0.1:9/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        p = self.prov(base="http://127.0.0.1:%d/v1" % srv.server_address[1])
        with self.assertRaises(D.DataCrunchError) as cm:
            p.offers("any")
        self.assertIn("redirect", str(cm.exception))
        self.assertEqual(hits, ["/v1/oauth2/token"])

    def test_odd_shapes(self):
        p = self.prov()
        p.instance_types()
        self.fake.fail("offers", times=1, status=200)      # a 200 with an {"error"} dict where a list belongs
        with self.assertRaises(D.DataCrunchError) as cm:
            p.instance_types()
        self.assertIn("shape", str(cm.exception))


class TestRealProcess(Base):
    def _env(self, **kw):
        env = dict(os.environ, PYTHONPATH=ROOT, DATACRUNCH_CLIENT_ID=CLIENT_ID, DATACRUNCH_CLIENT_SECRET=self.key,
                   LP_GPUPROV_DATACRUNCH_BASE=self.fake.base_url)
        for k in ("VERDA_CLIENT_ID", "VERDA_CLIENT_SECRET", "LP_GPUPROV_DATACRUNCH_MARKET"):
            env.pop(k, None)
        env.update(kw)
        return {k: v for k, v in env.items() if v is not None}

    def cli(self, *args, **env):
        r = subprocess.run([sys.executable, "-m", "lp.gpuprov.datacrunch"] + list(args), env=self._env(**env),
                           capture_output=True, text=True, timeout=60, cwd=ROOT)
        self.assertNotIn(self.key, r.stdout + r.stderr)
        return r

    def test_cli_json_and_exit_codes(self):
        r = self.cli("offers", "any", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["offers"][0]["instance_type"], "1RTX6000ADA.10V")
        self.assertIn("1V100.6V", " ".join(out["notes"]))
        r = self.cli("offers", "A100", "--spot", "--json")
        self.assertTrue(json.loads(r.stdout)["offers"][0]["spot"])
        r = self.cli("types", "--json")
        self.assertEqual(len(json.loads(r.stdout)["types"]), 4)
        r = self.cli("ready", "--json", DATACRUNCH_CLIENT_SECRET=None)
        self.assertEqual(r.returncode, 9)
        self.assertFalse(json.loads(r.stdout)["ok"])
        r = self.cli("offers", "--json", DATACRUNCH_CLIENT_SECRET="nope")
        self.assertEqual(r.returncode, 13)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "forbidden")
        r = self.cli("offers", "--json", LP_GPUPROV_DATACRUNCH_BASE="http://127.0.0.1:9/v1")
        self.assertEqual(r.returncode, 12)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "network")
        r = self.cli("status", "i9999", "--json")
        self.assertEqual(r.returncode, 6)
        r = self.cli("bogus")
        self.assertEqual(r.returncode, 2)
        self.assertFalse(self.calls("POST", "/instances"))          # the CLI never rents

    def test_end_to_end_rent_with_real_store(self):
        script = r'''
import json, sys
from lp.gpuprov.datacrunch import DataCrunchRental
from lp.machine import store
from lp.util import LpError
p = DataCrunchRental(sleep=lambda s: None, save=store.save, stop_step=0)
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
                  "states": states, "gone": p.gone(rec), "owner": store.owner_id(), "label": rec["label"],
                  "saved_pid": saved.get("provider_id"), "refused": refused, "grants": p.token_grants}))
'''
        home = tempfile.mkdtemp(prefix="lpc-dc-e2e-")
        self.addCleanup(shutil.rmtree, home, True)
        r = subprocess.run([sys.executable, "-c", script, PUB], env=self._env(LP_HOME=home), capture_output=True,
                           text=True, timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ready"])
        self.assertEqual(out["offers"], ["1RTX6000ADA.10V@FIN-01", "1A100.40S.22V@FIN-02", "1H100.80S.30V@FIN-01"])
        self.assertEqual(out["states"], ["loading", "running", "running"])
        self.assertTrue(out["gone"])
        self.assertEqual(out["saved_pid"], out["provider_id"])
        self.assertTrue(out["label"].startswith("lpc-gpu-") and (".o%s.d" % out["owner"]) in out["label"], out["label"])
        self.assertEqual(out["refused"][0], 4)
        self.assertIn("daily cap", out["refused"][1])
        self.assertEqual(out["grants"], ["client_credentials"])
        self.assertEqual(len(self.calls("POST", "/instances")), 1)
        self.assertIn("1V100.6V", r.stderr)
        self.assertNotIn(self.key, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
