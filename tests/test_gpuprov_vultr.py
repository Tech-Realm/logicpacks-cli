"""lp.gpuprov.vultr against a stateful fake Vultr API v2 on 127.0.0.1 (tests/gpukit/vultr_dialect.py over the gpukit model).
No real Vultr call, no rental, no spend. stdlib only. Runs under unittest and pytest."""
import json
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from lp.util import LpError  # noqa: E402
from lp.gpuprov import vultr as V  # noqa: E402
from gpukit import conformance as K  # noqa: E402
from gpukit.fakerental import contains_key  # noqa: E402
from gpukit.vultr_dialect import PASSWORD, VultrDialect, VultrFake  # noqa: E402

OWNER = "0123456789ab"
OTHER = "fedcba987654"
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIVultrTESTpublicKEYonlyAAAAAAAAAAAAAAAA me@laptop"
OPTS = {"max_price": 10.0, "hours": 1.0}


def _no_proxy(test):
    """127.0.0.1 past any proxy for this test only; the old values come back after it (a unittest run shares os.environ:
    a leaked no_proxy=127.0.0.1 made test_keys_local's proxy check pass straight by the proxy)."""
    for k in ("NO_PROXY", "no_proxy"):
        old = os.environ.get(k)
        test.addCleanup(lambda k=k, old=old: os.environ.pop(k, None) if old is None else os.environ.__setitem__(k, old))
        have = [x for x in (old or "").split(",") if x]
        os.environ[k] = ",".join(have + [h for h in ("127.0.0.1", "localhost") if h not in have])


class Base(unittest.TestCase):
    def setUp(self):
        _no_proxy(self)
        self.key = K.new_key()
        self.d = VultrDialect()
        self.fake = VultrFake(key=self.key, dialect=self.d).start()
        self.addCleanup(self.fake.stop)
        self.records = {}
        self.saved = []
        self.slept = []

    def save(self, rec):
        self.records[rec["id"]] = dict(rec)
        self.saved.append(json.dumps(rec, default=repr))

    def prov(self, key=True, **kw):
        getter = key if callable(key) else ((lambda: self.key) if key else (lambda: None))
        args = dict(key=getter, base=self.fake.base_url + "/v2",
                    owner_id=lambda: OWNER, save=self.save, sleep=self.slept.append,
                    known_ids=lambda: [r["provider_id"] for r in self.records.values() if r.get("provider_id")])
        args.update(kw)
        return V.VultrRental(**args)

    def rec(self, n=1, deadline=None):
        now = int(time.time())
        return {"id": "gpu-t%d" % n, "lpc": True, "created": now, "deadline": deadline or now + 3600, "max_hours": 1.0}

    def rent(self, p, gpu="any", n=1, **kw):
        offer = p.offers(gpu, disk_gb=30, limit=5)[0]
        r = self.rec(n, **kw)
        p.rent(r, offer, PUB, dict(OPTS))
        return r

    def calls(self, method, prefix):
        return [r for r in self.fake.requests if r["method"] == method and r["path"].startswith(prefix)]


class Conformance(Base):
    def test_all_gpukit_scenarios(self):
        self.fake.stop()
        fake = VultrFake(key=self.key, dialect=VultrDialect()).start()
        self.addCleanup(fake.stop)
        from gpukit.vultr_dialect import make
        r = K.run_conformance(make, fake)
        self.assertTrue(r.ok, str(r))
        self.assertEqual(len([x for x in r.results if x.ok and not x.skipped]), len(K.SCENARIOS))


class Offers(Base):
    def test_cheapest_first_gpu_only_stock_only(self):
        o = self.prov().offers("any", limit=0)
        self.assertEqual([x["dph"] for x in o], sorted(x["dph"] for x in o))
        self.assertNotIn("o-free", [x["plan"] for x in o])           # $0 plan dropped
        self.assertNotIn("o-gone", [x["plan"] for x in o])           # no stock in its region
        self.assertEqual(o[0]["id"], "o-3090-a@us-east")
        self.assertEqual(o[0]["gpu"], "RTX 3090")
        self.assertEqual(o[0]["where"], "Vultr New Jersey, US")
        self.assertTrue(all(x["provider"] == "vultr" and x["stock_checked"] for x in o))

    def test_gpu_matching(self):
        p = self.prov()
        self.assertEqual({x["plan"] for x in p.offers("RTX4090", limit=0)}, {"o-4090-a", "o-4090-b"})
        self.assertEqual({x["plan"] for x in p.offers("4090", limit=0)}, {"o-4090-a", "o-4090-b"})
        self.assertEqual({x["plan"] for x in p.offers("a100", limit=0)}, {"o-a100-a"})
        self.assertEqual(p.offers("A10", limit=0), [])
        self.assertTrue(V.gpu_matches("L40S", {"gpu_type": "NVIDIA_L40S"}))
        self.assertFalse(V.gpu_matches("L40", {"gpu_type": "NVIDIA_L40S"}))
        self.assertEqual(V.gpu_name({"gpu_type": "NVIDIA_A100"}), "A100")
        self.assertEqual(V.gpu_name({"gpu_type": "AMD_MI300X"}), "MI300X")

    def test_pagination_followed(self):
        self.d.page_size = 2
        o = self.prov().offers("any", limit=0)
        self.assertEqual(len(o), 4)
        self.assertGreaterEqual(len(self.calls("GET", "/v2/plans")), 3)

    def test_disk_too_small_dropped_and_hourly_from_monthly(self):
        self.assertEqual(self.prov().offers("any", disk_gb=500, limit=0), [])
        self.assertAlmostEqual(V.plan_dph({"monthly_cost": 730.0}), 1.0)
        self.assertEqual(V.plan_dph({"hourly_cost": 0.5, "monthly_cost": 730}), 0.5)

    def test_stock_unknown_keeps_offer_with_note(self):
        p = self.prov()
        real = p.call

        def flaky(method, path, body=None, query=None, **kw):
            if path.endswith("/availability"):
                raise V.VultrError("Vultr answered HTTP 502: x", code=V.EXIT_NETWORK, http=502)
            return real(method, path, body=body, query=query, **kw)
        p.call = flaky
        o = p.offers("any", limit=0)
        self.assertIn("o-gone@eu-west", [x["id"] for x in o])
        self.assertFalse(any(x["stock_checked"] for x in o))
        self.assertTrue(p.notes)

    def test_slow_stock_checks_are_bounded(self):
        p = self.prov()
        real = p._stock_one

        def slow(region):
            if region == "eu-west":
                time.sleep(2.0)
            return real(region)
        p._stock_one = slow
        old = V.OFFERS_BUDGET
        V.OFFERS_BUDGET = 0.5
        self.addCleanup(setattr, V, "OFFERS_BUDGET", old)
        t0 = time.time()
        o = p.offers("any", limit=0)
        self.assertLess(time.time() - t0, 1.8)
        eu = [x for x in o if x["region_id"] == "eu-west"]
        self.assertTrue(eu and not any(x["stock_checked"] for x in eu))       # unknown: kept
        self.assertTrue(all(x["stock_checked"] for x in o if x["region_id"] != "eu-west"))
        self.assertTrue(any("did not answer within" in n for n in p.notes), p.notes)

    def test_stock_checks_run_in_parallel(self):
        p = self.prov()
        real = p._stock_one

        def slow(region):
            time.sleep(0.6)
            return real(region)
        p._stock_one = slow
        t0 = time.time()
        p.offers("any", limit=0)                                          # 3 regions, 0.6 s each
        self.assertLess(time.time() - t0, 1.5)

    def test_plain_http_refused_for_remote_base(self):
        p = self.prov(base="http://api.vultr.example/v2")
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, V.EXIT_USAGE)


class Rent(Base):
    def test_rent_sets_id_tags_label_and_drops_password(self):
        p = self.prov()
        r = self.rent(p)
        self.assertTrue(r["provider_id"])
        x = self.d.extra[r["provider_id"]]
        self.assertEqual(x["tags"], ["lpc", "lpc-o" + OWNER, "lpc-rgpu-t1", "lpc-d%d" % r["deadline"]])
        self.assertEqual(r["label"], "lpc-%s-gpu-t1-d%d" % (OWNER, r["deadline"]))
        self.assertEqual(x["os_id"], V.DEFAULT_OS_ID)
        self.assertFalse(any(PASSWORD in s for s in self.saved))
        self.assertNotIn(PASSWORD, json.dumps(r))
        self.assertEqual(self.records["gpu-t1"]["provider_id"], r["provider_id"])
        body = self.d.bodies[-1]
        self.assertEqual(body["backups"], "disabled")
        self.assertFalse(contains_key(json.dumps(body), self.key))

    def test_public_key_uploaded_once_and_reused(self):
        p = self.prov()
        self.rent(p, n=1)
        self.rent(p, n=2, )
        other_comment = PUB.rsplit(" ", 1)[0] + " other@box"
        r3 = self.rec(3)
        p.rent(r3, p.offers("any")[0], other_comment, dict(OPTS))
        self.assertEqual(len(self.d.ssh_keys), 1)
        self.assertEqual(len(self.calls("POST", "/v2/ssh-keys")), 1)
        self.assertEqual(self.d.ssh_keys[0]["ssh_key"], " ".join(PUB.split()[:2]) + " lpc")

    def test_private_key_never_uploaded(self):
        p = self.prov()
        offer = p.offers("any")[0]
        for bad in ("-----BEGIN OPENSSH " "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----",
                    "not a key", ""):
            r = self.rec(9)
            with self.assertRaises(LpError) as c:
                p.rent(r, offer, bad, dict(OPTS))
            self.assertEqual(c.exception.code, V.EXIT_USAGE)
            self.assertFalse(r.get("provider_id"))
        self.assertEqual(self.calls("POST", "/v2/ssh-keys"), [])
        self.assertEqual(self.calls("POST", "/v2/instances"), [])

    def test_above_max_price_and_policy_refuse_before_any_call(self):
        p = self.prov()
        offer = p.offers("a100")[0]
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), offer, PUB, {"max_price": 0.5})
        self.assertEqual(c.exception.code, V.EXIT_LIMIT)

        class Refused(LpError):
            pass

        def policy(dph, maxp, hours):
            raise Refused("daily cap")
        with self.assertRaises(Refused):
            self.prov(policy_check=policy).rent(self.rec(), offer, PUB, dict(OPTS))
        self.assertEqual(self.calls("POST", "/v2/instances"), [])

    def test_refuses_without_save_hook(self):
        p = self.prov(save=None)
        with self.assertRaises(LpError):
            p.rent(self.rec(), p.offers("any")[0], PUB, dict(OPTS))
        self.assertEqual(self.calls("POST", "/v2/instances"), [])


class OfferTakenAndAccount(Base):
    def test_offer_taken_when_sold_out(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.fake.model.sold_out = True
        r = self.rec()
        with self.assertRaises(V.OfferTaken) as c:
            p.rent(r, offer, PUB, dict(OPTS))
        self.assertIn("nothing was rented", str(c.exception))
        self.assertTrue(getattr(c.exception, "offer_taken", False))
        self.assertFalse(r.get("provider_id"))
        self.assertEqual(self.fake.model.instances, {})

    def test_balance_and_account_limit_wording_is_limit_not_offer_taken(self):
        for msg in ("Insufficient account balance", "not enough credit on the account",
                    "You have reached the maximum monthly fee limit for this account",
                    "Server add failed: payment method required"):
            p = self.prov()
            offer = p.offers("any")[0]
            self.d.create_status = 400
            self.d.create_message = msg
            r = self.rec()
            with self.assertRaises(V.VultrError) as c:
                p.rent(r, offer, PUB, dict(OPTS))
            self.assertNotIsInstance(c.exception, V.OfferTaken, msg)
            self.assertEqual(c.exception.code, V.EXIT_LIMIT, msg)
            self.assertIn(msg[:20], str(c.exception))
            self.assertIn("nothing was rented", str(c.exception))
            self.assertFalse(r.get("provider_id"))

    def test_stock_wording_is_offer_taken(self):
        for msg in ("Plan is not available in the selected region", "out of stock", "insufficient capacity"):
            p = self.prov()
            offer = p.offers("any")[0]
            self.d.create_status = 400
            self.d.create_message = msg
            with self.assertRaises(V.OfferTaken, msg=msg):
                p.rent(self.rec(), offer, PUB, dict(OPTS))

    def test_402_billing_is_limit_not_offer_taken(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.d.create_status = 402
        self.d.create_message = "Payment required: add funds"
        r = self.rec()
        with self.assertRaises(V.VultrError) as c:
            p.rent(r, offer, PUB, dict(OPTS))
        self.assertNotIsInstance(c.exception, V.OfferTaken)
        self.assertEqual((c.exception.code, c.exception.http), (V.EXIT_LIMIT, 402))
        self.assertIn("Billing", str(c.exception))
        self.assertFalse(r.get("provider_id"))
        self.assertEqual(self.calls("GET", "/v2/instances"), [])       # no lost-create lookup for a clear refusal

    def test_403_access_control_is_forbidden(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.d.create_status = 403
        self.d.create_message = "Unauthorized IP address: 203.0.113.9"
        with self.assertRaises(V.VultrError) as c:
            p.rent(self.rec(), offer, PUB, dict(OPTS))
        self.assertEqual((c.exception.code, c.exception.http), (V.EXIT_FORBIDDEN, 403))
        self.assertIn("Access Control", str(c.exception))

    def test_verify_account_errors(self):
        self.assertEqual(self.prov().verify(), (True, ""))
        for st, word in ((401, "refused the key"), (403, "Access Control"), (402, "Billing")):
            self.d.account_status = st
            ok, why = self.prov().verify()
            self.assertFalse(ok)
            self.assertIn(word, why)
        self.d.account_status = 503
        with self.assertRaises(LpError) as c:
            self.prov().verify()
        self.assertEqual(c.exception.code, V.EXIT_NETWORK)
        self.assertEqual(self.prov(key=False).verify(), (False, V.KEY_HELP))

    def test_wrong_key_is_forbidden_and_scrubbed(self):
        p = self.prov(key=lambda: "wrongkey_" + "z" * 20)
        with self.assertRaises(V.VultrError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, V.EXIT_FORBIDDEN)
        self.assertNotIn("wrongkey_", str(c.exception))

    def test_ssh_key_402_stops_rent(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.d.ssh_status = 402
        with self.assertRaises(V.VultrError) as c:
            p.rent(self.rec(), offer, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, V.EXIT_LIMIT)
        self.assertEqual(self.calls("POST", "/v2/instances"), [])


class LostCreate(Base):
    def test_504_after_create_is_found_by_label(self):
        p = self.prov()
        self.d.lose_create = 1
        r = self.rent(p)
        self.assertTrue(r["provider_id"])
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(len(self.fake.model.instances), 1)

    def test_no_answer_then_found(self):
        p = self.prov(timeout=0.4)
        self.d.lose_create = 1
        self.d.lose_create_sleep = 1.2
        r = self.rent(p)
        self.assertTrue(self.fake.listed(r["provider_id"]))

    def test_lost_create_and_list_down_is_rent_unknown(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.d.lose_create = 1
        self.fake.fail("list", times=None, status=503)
        r = self.rec()
        with self.assertRaises(V.RentUnknown) as c:
            p.rent(r, offer, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, V.EXIT_NETWORK)
        self.assertIn("MAY bill", str(c.exception))
        self.assertFalse(r.get("provider_id"))
        self.assertEqual(len(self.fake.model.instances), 1)             # it did start: adopt must find it later
        self.fake.clear_faults()
        self.records.clear()
        notes = p.adopt()
        self.assertTrue(notes)
        self.assertIn("gpu-t1", self.records)
        self.assertTrue(self.records["gpu-t1"]["provider_id"])

    def test_no_answer_and_not_listed_is_rent_unknown(self):
        p = self.prov(timeout=0.4)
        offer = p.offers("any")[0]
        real = p.call

        def call(method, path, body=None, query=None, **kw):
            if method == "POST" and path == "/instances":
                raise V.VultrError("Vultr does not answer (timed out)", code=V.EXIT_NETWORK)
            return real(method, path, body=body, query=query, **kw)
        p.call = call
        with self.assertRaises(V.RentUnknown):
            p.rent(self.rec(), offer, PUB, dict(OPTS))

    def _post_raises(self, p, err, create_first=False):
        real = p.call

        def call(method, path, body=None, query=None, **kw):
            if method == "POST" and path == "/instances":
                if create_first:
                    real(method, path, body=body, query=query, **kw)
                if isinstance(err, dict):
                    return err
                raise err
            return real(method, path, body=body, query=query, **kw)
        p.call = call

    def test_504_and_not_listed_is_rent_unknown_after_polling(self):
        for st in (502, 503, 504):
            p = self.prov()
            offer = p.offers("any")[0]
            self._post_raises(p, V.VultrError("Vultr answered HTTP %d: gateway timeout" % st, code=V.EXIT_NETWORK,
                                              http=st, detail="gateway timeout"))
            del self.slept[:]
            r = self.rec()
            with self.assertRaises(V.RentUnknown) as c:
                p.rent(r, offer, PUB, dict(OPTS))
            self.assertIn("MAY bill", str(c.exception))
            self.assertNotIn("nothing was rented", str(c.exception))
            self.assertEqual(c.exception.code, V.EXIT_NETWORK)
            self.assertEqual(self.slept, list(V.LOST_LOOKUPS))            # looked again for about 30 s
            self.assertEqual(len([q for q in self.calls("GET", "/v2/instances") if "label" in str(q)]) > 0, True)

    def test_500_without_body_and_not_listed_is_rent_unknown(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self._post_raises(p, V.VultrError("Vultr answered HTTP 500: no detail", code=V.EXIT_NETWORK, http=500))
        with self.assertRaises(V.RentUnknown):
            p.rent(self.rec(), offer, PUB, dict(OPTS))

    def test_success_without_id_is_looked_up_never_offer_taken(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self._post_raises(p, {"instance": {"status": "pending"}}, create_first=True)
        r = self.rec()
        p.rent(r, offer, PUB, dict(OPTS))                                # created: found by its label
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(len(self.fake.model.instances), 1)
        p2 = self.prov()
        self._post_raises(p2, {"weird": True})                           # nothing listed: may bill, do not try another offer
        with self.assertRaises(V.RentUnknown) as c:
            p2.rent(self.rec(2), offer, PUB, dict(OPTS))
        self.assertNotIsInstance(c.exception, V.OfferTaken)
        self.assertIn("MAY bill", str(c.exception))

    def test_500_and_not_listed_is_plain_error(self):
        p = self.prov()
        offer = p.offers("any")[0]
        self.fake.fail("create", times=None, status=500, echo_auth=True)
        with self.assertRaises(V.VultrError) as c:
            p.rent(self.rec(), offer, PUB, dict(OPTS))
        self.assertNotIsInstance(c.exception, V.RentUnknown)
        self.assertIn("nothing was rented", str(c.exception))
        self.assertFalse(contains_key(str(c.exception), self.key))


class Stop(Base):
    def running(self, p):
        r = self.rent(p)
        for _ in range(10):
            if p.poll(r)["state"] == "running":
                r["ready_at"] = int(time.time())
                return r
        self.fail("never running")

    def test_poll_conn_is_port_22_root(self):
        p = self.prov()
        r = self.rent(p)
        first = p.poll(r)
        self.assertEqual((first["state"], first["conn"]), ("loading", None))
        r = self.running(p)
        st = p.poll(r)
        self.assertEqual(st["conn"], {"host": "127.0.0.1", "port": 22, "user": "root"})

    def test_destroy_retries_then_succeeds(self):
        p = self.prov()
        r = self.running(p)
        self.fake.fail("destroy", times=2, status=503)
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))
        self.assertEqual(self.fake.model.calls["destroy"], 3)
        self.assertEqual(self.slept[:2], [2.0, 4.0])

    def test_destroy_keeps_failing_raises_after_tries(self):
        p = self.prov()
        r = self.running(p)
        self.fake.fail("destroy", times=None, status=500)
        with self.assertRaises(LpError) as c:
            p.stop(r)
        self.assertIn("lpc gpu stop", str(c.exception))
        self.assertEqual(self.fake.model.calls["destroy"], p.destroy_tries)
        self.assertTrue(self.fake.listed(r["provider_id"]))

    def test_destroy_forbidden_not_retried(self):
        p = self.prov()
        r = self.running(p)
        self.fake.fail("destroy", times=None, status=403)
        with self.assertRaises(LpError):
            p.stop(r)
        self.assertEqual(self.fake.model.calls["destroy"], 1)

    def test_destroy_404_means_gone(self):
        p = self.prov()
        r = self.running(p)
        self.fake.model.gone_after = 0
        p.stop(r)
        p.stop(r)                                  # already gone: no error
        self.assertTrue(p.gone(r))

    def test_powered_off_after_ready_is_destroyed(self):
        p = self.prov()
        r = self.running(p)
        self.d.power[r["provider_id"]] = "stopped"
        self.fake.model.gone_after = 0
        st = p.poll(r)
        self.assertEqual(st["state"], "gone")
        self.assertFalse(self.fake.listed(r["provider_id"]))

    def test_powered_off_destroy_fails_stays_loading(self):
        p = self.prov()
        r = self.running(p)
        self.d.power[r["provider_id"]] = "stopped"
        self.fake.fail("destroy", times=None, status=500)
        st = p.poll(r)
        self.assertEqual(st["state"], "loading")
        self.assertIn("lpc gpu stop", st["msg"])

    def test_after_ssh_guard(self):
        p = self.prov()
        r = self.rec()
        r["idle_stop_minutes"] = 20
        seen = []

        class P:
            stdout = "guard-ok\n"
        p.after_ssh(r, lambda cmd: seen.append(cmd) or P)
        self.assertEqual(r["guard"], "poweroff")
        self.assertIn("guard.sh", seen[0])
        self.assertRegex(seen[0], r"guard\.sh \d+ 20 ")
        self.assertIn("sport = :22", seen[0])                          # non-tty ssh work (ssh host cmd, rsync, proxy) is not idle
        self.assertNotIn(self.key, seen[0])

        class Bad:
            stdout = "guard-missing"
        with self.assertRaises(LpError):
            p.after_ssh(self.rec(2), lambda cmd: Bad)


class SweepAdopt(Base):
    def seed(self, label, tags, started=None):
        pid = self.fake.seed(label, started=started)
        self.d.extra[pid] = {"tags": tags, "region": "us-east", "plan": "o-4090-a"}
        return pid

    def test_sweep_deadline_and_poweroff(self):
        now = int(time.time())
        past_mine = self.seed("x1", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-a", "lpc-d%d" % (now - 5)])
        live_mine = self.seed("x2", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-b", "lpc-d%d" % (now + 3600)])
        off_mine = self.seed("x3", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-c", "lpc-d%d" % (now + 3600)],
                             started=now - V.BOOT_GRACE - 60)
        self.d.power[off_mine] = "stopped"
        foreign_fresh = self.seed("x4", ["lpc", "lpc-o" + OTHER, "lpc-rgpu-d", "lpc-d%d" % (now - 60)])
        foreign_old = self.seed("x5", ["lpc", "lpc-o" + OTHER, "lpc-rgpu-e", "lpc-d%d" % (now - V.DEADLINE_GRACE - 60)])
        foreign_off = self.seed("x6", ["lpc", "lpc-o" + OTHER, "lpc-rgpu-f", "lpc-d%d" % (now + 3600)])
        self.d.power[foreign_off] = "stopped"
        untagged = self.fake.seed("someone-elses-box")
        self.fake.model.gone_after = 0
        notes = self.prov(load=lambda mid: None).sweep()
        self.assertEqual(len(notes), 3, notes)
        for pid in (past_mine, off_mine, foreign_old):
            self.assertFalse(self.fake.listed(pid), pid)
        for pid in (live_mine, foreign_fresh, foreign_off, untagged):
            self.assertTrue(self.fake.listed(pid), pid)

    def test_sweep_spares_a_powered_off_box_that_is_still_starting(self):
        now = int(time.time())
        starting = self.seed("x7", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-g", "lpc-d%d" % (now + 3600)], started=now - 30)
        ran = self.seed("x8", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-h", "lpc-d%d" % (now + 3600)], started=now - 30)
        for pid in (starting, ran):
            self.d.power[pid] = "stopped"
        self.fake.model.gone_after = 0
        recs = {"gpu-g": {"id": "gpu-g", "provider_id": starting},                          # another terminal is renting it
                "gpu-h": {"id": "gpu-h", "provider_id": ran, "ready_at": now - 20}}          # it ran, then powered off
        notes = self.prov(load=recs.get).sweep()
        self.assertTrue(self.fake.listed(starting))
        self.assertFalse(self.fake.listed(ran))
        self.assertEqual(len(notes), 1, notes)

    def test_sweep_degrades(self):
        self.fake.fail("list", times=None, status=503)
        notes = self.prov().sweep()
        self.assertEqual(len(notes), 1)
        self.assertIn("vultr list failed", notes[0])

    def test_adopt_by_tag(self):
        started = int(time.time()) - 600
        mine = self.seed("renamed-by-user", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-z9"], started=started)
        foreign = self.seed("other", ["lpc", "lpc-o" + OTHER, "lpc-rgpu-y"])
        badid = self.seed("weird", ["lpc", "lpc-o" + OWNER, "lpc-r../../etc"])
        notes = self.prov().adopt()
        self.assertEqual(len(notes), 1, notes)
        r = self.records["gpu-z9"]
        self.assertEqual(r["provider_id"], mine)
        self.assertEqual(r["billing_start"], started)
        self.assertEqual(r["dph"], 0.39)
        self.assertFalse(any(x.get("provider_id") in (foreign, badid) for x in self.records.values()))
        self.assertEqual(self.prov().adopt(), [])                     # known now: not adopted twice

    def test_adopt_takes_state_from_vultr(self):
        off = self.seed("o1", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-s1"])
        self.d.power[off] = "stopped"
        on = self.seed("o2", ["lpc", "lpc-o" + OWNER, "lpc-rgpu-s2"])
        self.prov(load=lambda mid: None).adopt()
        self.assertEqual(self.records["gpu-s1"]["state"], "loading")
        self.assertEqual(self.records["gpu-s2"]["state"], "running")
        self.assertEqual(self.records["gpu-s2"]["provider_id"], on)

    def test_adopt_merges_into_existing_record(self):
        mine = self.seed("lpc-%s-gpu-m1-d%d" % (OWNER, int(time.time()) + 900), [])
        old = {"id": "gpu-m1", "lpc": True, "state": "failed", "end_reason": "never rented", "max_hours": 0.25}
        p = self.prov(load=lambda mid: dict(old) if mid == "gpu-m1" else None)
        self.assertTrue(p.adopt())
        r = self.records["gpu-m1"]
        self.assertEqual((r["provider_id"], r["state"], r["end_reason"], r["max_hours"]), (mine, "running", None, 0.25))
        self.assertTrue(r["deadline"])


class Cli(Base):
    def run_cli(self, *args, key=True, base=None):
        env = dict(os.environ)
        env.pop("VULTR_API_KEY", None)
        env["LP_GPUPROV_VULTR_BASE"] = base or self.fake.base_url + "/v2"
        if key:
            env["VULTR_API_KEY"] = key if isinstance(key, str) else self.key
        p = subprocess.run([sys.executable, "-m", "lp.gpuprov.vultr"] + list(args), cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertFalse(contains_key(p.stdout + p.stderr, self.key))
        return p

    def test_offers_json(self):
        p = self.run_cli("offers", "RTX4090", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual(d["provider"], "vultr")
        self.assertEqual([o["id"] for o in d["offers"]], ["o-4090-a@us-east", "o-4090-b@eu-west"])

    def test_offers_text(self):
        p = self.run_cli("offers", "a100")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("o-a100-a@us-west", p.stdout)
        self.assertIn("$1.490/h", p.stdout)

    def test_ready_codes(self):
        p = self.run_cli("ready", "--offline", "--json", key=False)
        self.assertEqual(p.returncode, V.EXIT_NO_KEY)
        self.assertFalse(json.loads(p.stdout)["ready"])
        p = self.run_cli("ready", "--json")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(json.loads(p.stdout)["checked"])
        p = self.run_cli("ready", "--json", key="bad_" + "q" * 30)
        self.assertEqual(p.returncode, V.EXIT_FORBIDDEN)
        self.assertNotIn("bad_", p.stdout)
        self.d.account_status = 402                                      # billing is limit (7), not forbidden
        p = self.run_cli("ready", "--json")
        self.assertEqual(p.returncode, V.EXIT_LIMIT, p.stdout)
        self.assertEqual(json.loads(p.stdout)["code"], V.EXIT_LIMIT)
        self.d.account_status = 403
        p = self.run_cli("ready", "--json")
        self.assertEqual(p.returncode, V.EXIT_FORBIDDEN, p.stdout)

    def test_usage_error_json(self):
        p = self.run_cli("rent", "--json")
        self.assertEqual(p.returncode, V.EXIT_USAGE)
        self.assertEqual(json.loads(p.stdout)["code"], V.EXIT_USAGE)

    def test_vultr_down_is_network(self):
        base = self.fake.base_url + "/v2"
        self.fake.stop()
        p = self.run_cli("offers", "--json", base=base)
        self.assertEqual(p.returncode, V.EXIT_NETWORK)
        self.assertIn("does not answer", json.loads(p.stdout)["error"])


if __name__ == "__main__":
    unittest.main()
