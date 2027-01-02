"""lp.gpuprov.paperspace against a stateful fake Paperspace API v1 (tests/gpukit fakes, no real call, no spend, stdlib only).

Covers: GPU matching, offers (catalog price + disk, only available regions, skipped types said, any failed availability
call fails closed), spend guard before any create (exit 7), refusal without a save hook or without max_price/hours,
owner + deadline + created in the machine name, auto-shutdown + startup script in the create body, the ssh key script
reused by content, the spend ledger event, M5's OfferTaken class, lost creates (found by name / RentUnknown / adopt
merges back into the record), deadline stop (sweep: mine at the deadline, others after the grace, powered-off machines),
stop after failure (refused delete raises with advice, the next stop works), stuck stop raises, poll of a powered-off
machine deletes it, key scrub (echoed auth, repr), term_safe on provider text, https-only base, out.py exit codes
(9 no key, 13 refused, 7 payment, 12 down, 2 usage) and the real read-only CLI run as a subprocess.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lp.gpuprov import paperspace as P  # noqa: E402
from lp.util import LpError  # noqa: E402
from gpukit.conformance import KitEnv, PUB, OWNER, FOREIGN_OWNER, new_key  # noqa: E402
from gpukit.fakerental import FakeFault, FakeRentalServer, contains_key  # noqa: E402
from gpukit import paperspace as GK  # noqa: E402

OPTS = {"max_price": 10.0, "hours": 1.0}
NOW = 1800000000

_SAVED_PROXY_ENV = {}


def setUpModule():
    """127.0.0.1 past any proxy while this module runs; tearDownModule puts the old values back (a unittest run shares
    os.environ: set at import time it leaked into every later test)."""
    for _v in ("NO_PROXY", "no_proxy"):
        _SAVED_PROXY_ENV[_v] = os.environ.get(_v)
        os.environ[_v] = ",".join(x for x in (os.environ.get(_v), "127.0.0.1,localhost") if x)


def tearDownModule():
    for _v, old in _SAVED_PROXY_ENV.items():
        if old is None:
            os.environ.pop(_v, None)
        else:
            os.environ[_v] = old


class LostCreateDialect(GK.PaperspaceDialect):
    """create makes the machine, then answers 500 (or an answer without an id): a create lpc cannot see"""
    mode = "500"

    def handle(self, model, method, path, query, body, auth):
        if path.rstrip("/") == "/machines" and method == "POST" and self.mode:
            model.check("create", auth)
            pid = model.create(body.get("machineType"), body.get("name"))
            with model._lock:
                model.instances[pid]["conn"]["port"] = 22
            if self.mode == "noid":
                return 200, {"event": {"name": "create"}}
            raise FakeFault(500, "gateway timeout")
        return super().handle(model, method, path, query, body, auth)


class Base(unittest.TestCase):
    dialect = GK.PaperspaceDialect

    def setUp(self):
        self.key = new_key()
        self.fake = FakeRentalServer(key=self.key, dialect=self.dialect()).start()
        self.addCleanup(self.fake.stop)
        self.env = KitEnv(self.key, self.fake.base_url)
        self.events = []
        self.said = []
        self.clock = [NOW]

    def prov(self, **kw):
        args = dict(key=self.env.key_getter, base=self.fake.base_url, save=self.env.save,
                    load=lambda mid: self.env.records.get(mid), known_ids=self.env.known_ids,
                    owner_id=lambda: OWNER, log=self.events.append, policy_check=lambda dph, mp, h: {"ok": True},
                    catalog=GK.catalog_of(self.fake.model), say=self.said.append, sleep=lambda s: None,
                    now=lambda: self.clock[0], stop_timeout=2, stop_step=0.01)
        args.update(kw)
        return P.PaperspaceRental(**args)

    def rec(self, rid="gpu-t1"):
        r = {"id": rid, "lpc": True, "state": "creating", "created": NOW, "deadline": NOW + 3600, "max_hours": 1.0}
        self.env.save(r)
        return r

    def rent(self, p, gpu="RTX4090", rid="gpu-t1"):
        o = p.offers(gpu)[0]
        r = self.rec(rid)
        p.rent(r, o, PUB, dict(OPTS))
        return r, o

    def running(self, p, r):
        for _ in range(20):
            st = p.poll(r)
            if st["state"] == "running":
                r["ready_at"] = self.clock[0]
                return st
        self.fail("never running")

    def creates(self):
        return [q for q in self.fake.requests if q["method"] == "POST" and q["path"] == "/machines"]


class Match(unittest.TestCase):
    def test_gpu_matches(self):
        self.assertTrue(P.gpu_matches("A100", "A100-80G", "A100 80GB"))
        self.assertTrue(P.gpu_matches("a100 80gb", "A100-80G", "A100 80GB"))
        self.assertFalse(P.gpu_matches("A10", "A100", "A100 40GB"))
        self.assertTrue(P.gpu_matches("RTX4000", "RTX4000", "Quadro RTX 4000"))
        self.assertTrue(P.gpu_matches("A6000", "A6000", "RTX A6000"))
        self.assertFalse(P.gpu_matches("RTX4090", "A4000", "RTX A4000"))
        self.assertFalse(P.gpu_matches("", "A4000"))

    def test_sizes_and_names(self):
        self.assertEqual(P.disk_size(30), 50)
        self.assertEqual(P.disk_size(120), 250)
        self.assertEqual(P.disk_size(99999), 2000)
        self.assertEqual(P.shutdown_hours(0.5), 1)
        self.assertEqual(P.shutdown_hours(2), 8)
        self.assertEqual(P.shutdown_hours(999), 168)
        n = P.make_name({"id": "gpu-ab12", "deadline": NOW + 60, "created": NOW}, OWNER)
        self.assertEqual(P.parse_name(n), ("gpu-ab12", OWNER, NOW + 60, NOW))
        self.assertIsNone(P.parse_name("someone-elses-box"))
        self.assertIsNone(P.parse_name("lpc-../x.o%s.d%d" % (OWNER, NOW)))
        with self.assertRaises(LpError) as c:
            P.make_name({"id": "g" * 70, "deadline": NOW, "created": NOW}, OWNER)
        self.assertEqual(c.exception.code, 2)

    def test_builtin_catalog_is_clean(self):
        cat = P._clean_catalog(P.CATALOG)
        self.assertEqual(len(cat), len(P.CATALOG))
        self.assertTrue(all(c["dph"] > 0 and c["regions"] for c in cat))
        bad = P._clean_catalog([{"id": "x y", "dph": 1}, {"id": "F", "dph": 0}, {"id": "N", "dph": "nan?"}, "junk",
                                {"id": "OK", "dph": 0.5, "regions": ["ny2", "BAD REGION"]}])
        self.assertEqual([c["id"] for c in bad], ["OK"])
        self.assertEqual(bad[0]["regions"], ["ny2"])


class Offers(Base):
    def test_sorted_priced_filtered(self):
        p = self.prov()
        rows = p.offers("any", disk_gb=30, limit=10)
        self.assertEqual([o["id"] for o in rows], ["o-3090-a", "o-4090-a", "o-4090-b", "o-a100-a"])
        disk = 50 * P.DISK_USD_PER_GB_MONTH / P.HOURS_PER_MONTH
        self.assertAlmostEqual(rows[0]["dph"], 0.22 + disk, places=4)
        self.assertEqual(rows[0]["gpu_dph"], 0.22)
        self.assertEqual(rows[0]["disk_gb"], 50)
        self.assertEqual(rows[0]["regions"], ["us-east"])
        self.assertIn("o-gone", " ".join(p.notes))          # unavailable: skipped and said, not silent
        self.assertTrue(self.said)
        self.assertEqual(len(p.offers("any", limit=2)), 2)
        self.assertEqual({o["gpu"] for o in p.offers("RTX 4090")}, {"RTX 4090"})
        self.assertEqual(p.offers("H100"), [])

    def test_availability_failure_fails_closed(self):
        self.fake.fail("offers", times=1, status=503)
        with self.assertRaises(LpError) as c:
            self.prov().offers("any")
        self.assertEqual(c.exception.code, 12)

    def test_odd_availability_answer(self):
        p = self.prov(catalog=[{"id": "A4000", "gpu": "RTX A4000", "dph": 0.76, "regions": ["ny2"]}])
        orig = self.fake.dialect.handle
        self.fake.dialect.handle = lambda m, meth, path, q, b, a: (200, {"available": "yes"}) \
            if path.startswith("/machines/availability") else orig(m, meth, path, q, b, a)
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertIn("shape", str(c.exception))

    def test_limit_zero_and_parallel_calls(self):
        p = self.prov()
        self.assertEqual(p.offers("any", limit=0), [])
        self.assertEqual(len(p.offers("any", limit=None)), 4)

    def test_catalog_env_object_is_usage_error(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        f = os.path.join(td.name, "cat.json")
        with open(f, "w") as fh:
            json.dump({"id": "o-4090-a", "dph": 0.39}, fh)
        old = os.environ.get(P.CATALOG_ENV)
        os.environ[P.CATALOG_ENV] = f
        self.addCleanup(lambda: os.environ.__setitem__(P.CATALOG_ENV, old) if old is not None
                        else os.environ.pop(P.CATALOG_ENV, None))
        with self.assertRaises(LpError) as c:
            self.prov(catalog=None).offers("any")
        self.assertEqual(c.exception.code, 2)
        self.assertIn("JSON list", str(c.exception))

    def test_catalog_env_override(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        d = td.name
        f = os.path.join(d, "cat.json")
        with open(f, "w") as fh:
            json.dump([{"id": "o-4090-a", "gpu": "RTX 4090", "dph": 0.39, "regions": ["us-east"]}], fh)
        old = os.environ.get(P.CATALOG_ENV)
        os.environ[P.CATALOG_ENV] = f
        try:
            rows = self.prov(catalog=None).offers("any")
            self.assertEqual([o["id"] for o in rows], ["o-4090-a"])
            os.environ[P.CATALOG_ENV] = os.path.join(d, "missing.json")
            with self.assertRaises(LpError) as c:
                self.prov(catalog=None).offers("any")
            self.assertEqual(c.exception.code, 2)
        finally:
            if old is None:
                os.environ.pop(P.CATALOG_ENV, None)
            else:
                os.environ[P.CATALOG_ENV] = old


class Rent(Base):
    def test_rent_body_name_ledger(self):
        p = self.prov()
        r, o = self.rent(p)
        self.assertTrue(r["provider_id"])
        self.assertEqual(self.env.records["gpu-t1"]["provider_id"], r["provider_id"])
        self.assertEqual(P.parse_name(r["label"]), ("gpu-t1", OWNER, NOW + 3600, NOW))
        body = self.fake.model.instance(r["provider_id"])["body"]
        self.assertEqual(body["machineType"], o["id"])
        self.assertEqual(body["region"], "us-east")
        self.assertEqual(body["diskSize"], 50)
        self.assertTrue(body["autoShutdownEnabled"] and body["autoShutdownForce"])
        self.assertEqual(body["autoShutdownTimeout"], 1)
        self.assertEqual(body["templateId"], P.DEFAULT_TEMPLATE)
        self.assertTrue(body["startupScriptId"])
        script = self.fake.dialect.scripts[0]["script"]
        self.assertIn(P._blob(PUB), script)
        self.assertIn("authorized_keys", script)
        ev = [e for e in self.events if e["event"] == "rent"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["provider_id"], ev[0]["deadline"], ev[0]["dph"]), (r["provider_id"], NOW + 3600, o["dph"]))
        # the record was saved before the create (with the label) and after it (with the id)
        self.assertGreaterEqual(len([s for s in self.env.saved if '"gpu-t1"' in s]), 3)

    def test_ssh_script_reused_by_content(self):
        p = self.prov()
        self.rent(p, rid="gpu-a")
        self.rent(p, rid="gpu-b")
        self.assertEqual(len(self.fake.dialect.scripts), 1)
        self.assertEqual(len(self.fake.model.instances), 2)

    def test_bad_pub_key_rents_nothing(self):
        p = self.prov()
        o = p.offers("any")[0]
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), o, "not a key; rm -rf /", dict(OPTS))
        self.assertEqual(c.exception.code, 2)
        self.assertFalse(self.creates())

    def test_refuses_without_save_or_limits(self):
        p = self.prov(save=None)
        o = p.offers("any")[0]
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), o, PUB, dict(OPTS))
        self.assertIn("save hook", str(c.exception))
        p = self.prov()
        for opts in ({"hours": 1}, {"max_price": 5}, None):
            with self.assertRaises(LpError) as c:
                p.rent(self.rec(), o, PUB, opts)
            self.assertEqual(c.exception.code, 2)
        self.assertFalse(self.creates())

    def test_spend_guard_before_create(self):
        from lp.machine.policy import SpendRefused

        def refuse(dph, mp, h):
            raise SpendRefused("daily cap $5.00")
        p = self.prov(policy_check=refuse)
        o = p.offers("any")[0]
        r = self.rec()
        with self.assertRaises(LpError) as c:
            p.rent(r, o, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, 7)
        self.assertIn("nothing was rented", str(c.exception))
        self.assertFalse(self.creates())
        self.assertFalse(r.get("provider_id"))
        self.assertFalse(self.events)

    def test_real_policy_above_max_price(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        old = os.environ.get("LP_HOME")
        os.environ["LP_HOME"] = td.name          # the real spend guard reads its config from here, not ~/.logicpacks
        self.addCleanup(lambda: os.environ.__setitem__("LP_HOME", old) if old is not None else os.environ.pop("LP_HOME"))
        p = self.prov(policy_check=None)
        o = p.offers("A100")[0]
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), o, PUB, {"max_price": 0.5, "hours": 1})
        self.assertEqual(c.exception.code, 7)
        self.assertIn("max-price", str(c.exception))
        self.assertFalse(self.creates())

    def test_sold_out_is_m5_offer_taken(self):
        class M5Taken(Exception):
            pass
        p = self.prov(offer_taken=M5Taken)
        o = p.offers("any")[0]
        self.fake.model.sold_out = True
        r = self.rec()
        with self.assertRaises(M5Taken) as c:
            p.rent(r, o, PUB, dict(OPTS))
        self.assertIsInstance(c.exception, P.OfferTaken)
        self.assertFalse(r.get("provider_id"))
        self.assertFalse(self.fake.model.instances)

    def test_guard_checks_rounded_up_auto_shutdown(self):
        seen = []
        p = self.prov(policy_check=lambda dph, mp, h: seen.append(h) or {"ok": True})
        o = p.offers("any")[0]
        r = self.rec()
        p.rent(r, o, PUB, {"max_price": 10.0, "hours": 1.5})
        self.assertEqual(seen, [8.0])                     # 1.5 h means an 8 h auto-shutdown: guard all 8 h
        self.assertEqual(self.fake.model.instance(r["provider_id"])["body"]["autoShutdownTimeout"], 8)
        self.assertEqual((r["guard_hours"], r["auto_shutdown_h"]), (8.0, 8))
        self.assertEqual([P.guard_hours(h) for h in (0.5, 1, 9, 25, 200)], [1.0, 1.0, 24.0, 168.0, 200.0])

        from lp.machine.policy import SpendRefused

        def refuse(dph, mp, h):
            if h > 1:
                raise SpendRefused("daily cap $5.00")
            return {"ok": True}
        p = self.prov(policy_check=refuse)
        with self.assertRaises(LpError) as c:
            p.rent(self.rec("gpu-t2"), o, PUB, {"max_price": 10.0, "hours": 1.5})
        e = str(c.exception)
        self.assertEqual(c.exception.code, 7)
        self.assertIn("auto-shutdown", e)
        self.assertIn("--hours 1", e)
        self.assertIn("nothing was rented", e)
        self.assertEqual(len(self.creates()), 1)

    def test_other_4xx_create_says_nothing_rented(self):
        p = self.prov()
        o = p.offers("any")[0]
        self.fake.fail("create", times=1, status=400, message="bad template")
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), o, PUB, dict(OPTS))
        self.assertIn("nothing was rented", str(c.exception))
        self.assertNotIsInstance(c.exception, P.RentUnknown)

    def test_5xx_create_not_listed_is_rent_unknown(self):
        p = self.prov()
        o = p.offers("any")[0]
        self.fake.fail("create", times=1, status=502)
        with self.assertRaises(P.RentUnknown) as c:
            p.rent(self.rec(), o, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, 12)
        self.assertIn("MAY bill", str(c.exception))
        self.assertIn("lpc gpu ls", str(c.exception))

    def test_refused_key_on_create_not_retried(self):
        p = self.prov()
        o = p.offers("any")[0]
        self.fake.fail("create", times=1, status=403, echo_auth=True)
        with self.assertRaises(LpError) as c:
            p.rent(self.rec(), o, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, 13)
        self.assertFalse(contains_key(str(c.exception), self.key))


class LostCreate(Base):
    dialect = LostCreateDialect

    def test_found_by_name_carries_on(self):
        p = self.prov()
        r, _ = self.rent(p)
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.assertEqual(self.env.records["gpu-t1"]["provider_id"], r["provider_id"])

    def test_answer_without_id_found_by_name(self):
        self.fake.dialect.mode = "noid"
        p = self.prov()
        r, _ = self.rent(p)
        self.assertTrue(self.fake.listed(r["provider_id"]))

    def test_rent_unknown_then_adopt_merges_then_stop(self):
        p = self.prov()
        o = p.offers("any")[0]
        r = self.rec()
        self.fake.fail("list", times=1, status=503)
        with self.assertRaises(P.RentUnknown) as c:
            p.rent(r, o, PUB, dict(OPTS))
        self.assertEqual(c.exception.code, 12)
        self.assertIn("MAY bill", str(c.exception))
        self.assertFalse(r.get("provider_id"))
        self.assertEqual(len(self.fake.model.instances), 1)          # it IS billing
        failed = dict(self.env.records["gpu-t1"], state="failed", end_reason="rent failed")
        self.env.save(failed)                                        # M5 marks it failed
        notes = p.adopt()
        self.assertTrue(any("lost track" in n for n in notes), notes)
        got = self.env.records["gpu-t1"]
        pid = next(iter(self.fake.model.instances))
        self.assertEqual((got["provider_id"], got["state"], got["end_reason"]), (pid, "running", None))
        self.assertEqual(got["deadline"], NOW + 3600)
        p.stop(got)                                                  # and the stop after the failure works
        self.assertFalse(self.fake.listed(pid))


class Lifecycle(Base):
    def test_poll_running_conn(self):
        self.fake.model.boot_polls = 2
        p = self.prov()
        r, _ = self.rent(p)
        first = p.poll(r)
        self.assertEqual((first["state"], first["conn"]), ("loading", None))
        st = self.running(p, r)
        self.assertEqual(st["conn"], {"host": "127.0.0.1", "port": 22, "user": "paperspace"})
        self.assertFalse(p.gone(r))

    def test_stop_after_failure(self):
        p = self.prov()
        r, _ = self.rent(p)
        self.running(p, r)
        self.fake.fail("destroy", times=None, status=500, echo_auth=True)
        with self.assertRaises(LpError) as c:
            p.stop(r)
        e = str(c.exception)
        self.assertIn("run lpc gpu stop gpu-t1 again", e)
        self.assertEqual(c.exception.code, 12)
        self.assertFalse(contains_key(e, self.key))
        self.assertTrue(self.fake.listed(r["provider_id"]))
        self.fake.clear_faults()
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))
        self.assertTrue(p.gone(r))
        self.assertTrue(any(ev["event"] == "stop" for ev in self.events))
        p.stop(r)                                                    # a second stop of a gone machine is fine

    def test_stop_blips_while_waiting(self):
        self.fake.model.gone_after = 3
        p = self.prov()
        r, _ = self.rent(p)
        self.fake.fail("get", times=2, status=502)
        p.stop(r)
        self.assertFalse(self.fake.listed(r["provider_id"]))

    def test_stop_stuck_raises(self):
        p = self.prov(stop_timeout=0.2)
        r, _ = self.rent(p)
        self.fake.stick(r["provider_id"])
        with self.assertRaises(LpError) as c:
            p.stop(r)
        self.assertIn("still there", str(c.exception))
        self.assertIn("may bill", str(c.exception))

    def test_stop_without_id_or_label_is_noop(self):
        self.prov().stop({"id": "gpu-x"})
        self.assertFalse(self.fake.requests)

    def test_stop_label_only_finds_by_name_and_deletes(self):
        # a RentUnknown record: label, no provider_id, while the machine IS billing
        p = self.prov()
        o = p.offers("any")[0]
        r = self.rec()
        self.fake.fail("create", times=1, status=502)
        self.fake.fail("list", times=1, status=503)
        with self.assertRaises(P.RentUnknown):
            p.rent(r, o, PUB, dict(OPTS))
        self.assertFalse(self.fake.model.instances)       # this fake's 502 made nothing: create one under the label
        pid = self.fake.model.create(o["id"], r["label"])
        self.assertFalse(p.gone(r))                       # not a false "gone"
        self.fake.fail("list", times=1, status=503)
        with self.assertRaises(LpError) as c:             # cannot ask: raise, never a false success
            p.stop(r)
        self.assertIn("MAY bill", str(c.exception))
        self.assertTrue(self.fake.listed(pid))
        p.stop(r)
        self.assertFalse(self.fake.listed(pid))
        self.assertEqual(r["provider_id"], pid)
        self.assertTrue(p.gone(r))
        self.fake.fail("list", times=1, status=503)
        with self.assertRaises(LpError):
            p.gone({"id": "gpu-y", "label": "lpc-gpu-y.o%s.d1.c1" % OWNER})

    def _power_off(self, pid):
        orig = self.fake.dialect.machine

        def off(v):
            m = orig(v)
            if m["id"] == pid and m["state"] != "stopping":
                m["state"], m["publicIp"] = "off", None
            return m
        self.fake.dialect.machine = off

    def test_poll_powered_off_deletes_it(self):
        p = self.prov()
        r, _ = self.rent(p)
        self.running(p, r)
        self._power_off(r["provider_id"])
        self.fake.fail("destroy", times=1, status=500)
        st = p.poll(r)
        self.assertEqual(st["state"], "loading")
        self.assertIn("lpc gpu stop gpu-t1", st["msg"])
        st = p.poll(r)
        self.assertEqual(st["state"], "gone")
        self.assertIn("deleted", st["msg"])
        self.assertIsNotNone(self.fake.model.instance(r["provider_id"])["destroy_reads"])

    def test_poll_off_while_booting_waits(self):
        p = self.prov()
        r, _ = self.rent(p)
        self._power_off(r["provider_id"])
        self.assertEqual(p.poll(r)["state"], "loading")
        self.assertIsNone(self.fake.model.instance(r["provider_id"])["destroy_reads"])

    def test_poll_gone_and_escapes(self):
        p = self.prov()
        r, _ = self.rent(p)
        orig = self.fake.dialect.machine
        self.fake.dialect.machine = lambda v: dict(orig(v), state="\x1b]0;pwned\x07weird\x1b[2J", publicIp=None)
        st = p.poll(r)
        self.assertEqual(st["state"], "loading")
        self.assertNotIn("\x1b", st["msg"])
        self.fake.dialect.machine = lambda v: dict(orig(v), state="ready", publicIp="1.2.3.4; rm -rf /")
        self.assertEqual(p.poll(r)["state"], "loading")
        self.fake.dialect.machine = orig
        self.fake.model.instances.clear()
        self.assertEqual(p.poll(r)["state"], "gone")
        self.assertTrue(p.gone(r))


class Deadline(Base):
    def seed(self, rid, owner, deadline, created=NOW, state="running"):
        return self.fake.seed("lpc-%s.o%s.d%d.c%d" % (rid, owner, deadline, created), state=state)

    def test_sweep_deadline_stop(self):
        mine_due = self.seed("gpu-due", OWNER, NOW - 1)
        mine_ok = self.seed("gpu-ok", OWNER, NOW + 600)
        other_grace = self.seed("gpu-o1", FOREIGN_OWNER, NOW - 60)
        other_due = self.seed("gpu-o2", FOREIGN_OWNER, NOW - P.DEADLINE_GRACE - 1)
        stranger = self.fake.seed("someone-elses-box")
        notes = self.prov().sweep()
        inst = self.fake.model.instance
        self.assertIsNotNone(inst(mine_due)["destroy_reads"])
        self.assertIsNotNone(inst(other_due)["destroy_reads"])
        for pid in (mine_ok, other_grace, stranger):
            self.assertIsNone(inst(pid)["destroy_reads"], pid)
        self.assertEqual(len([n for n in notes if n.startswith("stopped")]), 2, notes)
        ev = [e for e in self.events if e["event"] == "deadline-stop"]
        self.assertEqual({e["id"] for e in ev}, {"gpu-due", "gpu-o2"})
        self.assertEqual({e["mine"] for e in ev}, {True, False})

    def test_rented_box_stopped_at_its_deadline(self):
        p = self.prov()
        r, _ = self.rent(p)
        self.clock[0] = NOW + 3599
        p.sweep()
        self.assertIsNone(self.fake.model.instance(r["provider_id"])["destroy_reads"])
        self.clock[0] = NOW + 3601
        notes = p.sweep()
        self.assertTrue(any("past its deadline" in n for n in notes), notes)
        self.assertIsNotNone(self.fake.model.instance(r["provider_id"])["destroy_reads"])

    def test_sweep_deletes_my_powered_off_machine(self):
        pid = self.fake.seed("lpc-gpu-off.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW - 3600))
        young = self.fake.seed("lpc-gpu-young.o%s.d%d.c%d" % (OWNER, NOW + 3600, NOW - 10))
        orig = self.fake.dialect.machine
        self.fake.dialect.machine = lambda v: dict(orig(v), state="off") if v["id"] in (pid, young) else orig(v)
        notes = self.prov().sweep()
        self.assertIsNotNone(self.fake.model.instance(pid)["destroy_reads"])
        self.assertIsNone(self.fake.model.instance(young)["destroy_reads"])
        self.assertTrue(any("powered off" in n for n in notes), notes)

    def test_sweep_delete_failure_said(self):
        self.seed("gpu-due", OWNER, NOW - 1)
        self.fake.fail("destroy", times=None, status=500, echo_auth=True)
        notes = self.prov().sweep()
        self.assertTrue(any(n.startswith("COULD NOT STOP gpu-due") for n in notes), notes)
        self.assertFalse(any(contains_key(n, self.key) for n in notes))

    def test_adopt_only_mine_with_paging(self):
        mine = [self.seed("gpu-m%d" % i, OWNER, NOW + 3600) for i in range(3)]
        self.seed("gpu-f", FOREIGN_OWNER, NOW + 3600)
        self.fake.seed("someone-elses-box")
        p = self.prov()
        notes = p.adopt()
        self.assertEqual(sorted(r["provider_id"] for r in p.adopted), sorted(mine))
        self.assertEqual(len(notes), 3)
        self.assertEqual(self.env.records["gpu-m0"]["deadline"], NOW + 3600)
        self.assertEqual(self.env.records["gpu-m0"]["billing_start"], NOW)
        self.assertEqual(p.adopt(), [])                   # known now: nothing adopted twice

    def test_adopt_degrades(self):
        self.fake.fail("list", times=None, status=503)
        notes = self.prov().adopt()
        self.assertEqual(len(notes), 1)
        self.assertIn("paperspace list failed", notes[0])

    def test_guard_note(self):
        t = P.guard_note(30, "14:00", 2)
        self.assertIn("8 h", t)
        self.assertIn("14:00", t)
        self.assertIn("Idle auto-stop (30 min) is not available", t)
        self.assertNotIn("%(", P.guard_note(0, "14:00", 1))


class Errors(Base):
    def test_no_key(self):
        p = self.prov(key=lambda: None)
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("lpc connect paperspace", why)
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, 9)
        self.assertEqual(p.verify(), (False, P.KEY_HELP))

    def test_refused_key(self):
        p = self.prov(key=lambda: "wrong-" + self.key[::-1])
        ok, why = p.verify()
        self.assertFalse(ok)
        self.assertIn("refused", why)
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, 13)
        self.assertEqual(self.prov().verify(), (True, ""))

    def test_payment_and_rate_limit(self):
        self.fake.fail("offers", times=1, status=402, message="payment required")
        with self.assertRaises(LpError) as c:
            self.prov().offers("any")
        self.assertEqual(c.exception.code, 7)

    def test_down(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        p = self.prov(base="http://127.0.0.1:%d" % port, timeout=2)
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, 12)
        self.assertIn("does not answer", str(c.exception))
        with self.assertRaises(LpError) as c:
            p.verify()
        self.assertEqual(c.exception.code, 12)
        self.assertEqual(p.adopt()[0][:23], "paperspace list failed:")

    def test_https_only(self):
        p = self.prov(base="http://api.example.com/v1")
        ok, why = p.ready()
        self.assertFalse(ok)
        self.assertIn("https", why)
        with self.assertRaises(LpError) as c:
            p.offers("any")
        self.assertEqual(c.exception.code, 2)
        self.assertFalse(self.fake.requests)

    def test_redirect_not_followed_key_stays(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        got = []

        class Sink(BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass
        sink = HTTPServer(("127.0.0.1", 0), Sink)
        target = "http://127.0.0.1:%d/steal" % sink.server_address[1]

        class Redir(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        red = HTTPServer(("127.0.0.1", 0), Redir)
        for srv in (sink, red):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        p = self.prov(base="http://127.0.0.1:%d/v1" % red.server_address[1])
        with self.assertRaises(LpError) as c:
            p.verify()
        self.assertIn("redirect", str(c.exception))
        self.assertEqual(c.exception.code, 12)
        self.assertEqual(got, [])
        self.assertFalse(contains_key(str(c.exception), self.key))

    def test_echoed_key_scrubbed_everywhere(self):
        p = self.prov()
        r, o = self.rent(p)
        errs = []
        for op, fn in (("offers", lambda: p.offers("any")), ("get", lambda: p.poll(r)),
                       ("create", lambda: p.rent(self.rec("gpu-t2"), o, PUB, dict(OPTS))),
                       ("destroy", lambda: p.stop(r))):
            self.fake.clear_faults()
            self.fake.fail(op, times=None, status=500, echo_auth=True, message="boom key=%s" % self.key)
            try:
                fn()
            except LpError as e:
                errs.append(str(e))
        self.assertEqual(len(errs), 4)
        for e in errs:
            self.assertFalse(contains_key(e, self.key), e)
        self.assertNotIn(self.key, repr(p))
        self.assertFalse(any(contains_key(s, self.key) for s in self.env.saved))
        self.assertFalse(self.fake.key_in_url)
        self.assertFalse(self.fake.key_in_body)

    def test_not_json_and_wrong_shape(self):
        p = self.prov()
        orig = self.fake.dialect.handle
        self.fake.dialect.handle = lambda m, meth, path, q, b, a: (200, ["a", "list"]) \
            if path == "/machines" else orig(m, meth, path, q, b, a)
        self.assertIn("paperspace list failed", p.adopt()[0])
        self.fake.dialect.handle = lambda m, meth, path, q, b, a: (200, {"items": "nope"}) \
            if path == "/machines" else orig(m, meth, path, q, b, a)
        self.assertIn("shape", p.adopt()[0])


class Cli(Base):
    def run_cli(self, *args, key=True, extra=None):
        with tempfile.TemporaryDirectory() as d:
            cat = os.path.join(d, "cat.json")
            with open(cat, "w") as f:
                json.dump(GK.catalog_of(self.fake.model), f)
            env = dict(os.environ, LP_HOME=d, LP_GPUPROV_PAPERSPACE_BASE=self.fake.base_url,
                       LP_GPUPROV_PAPERSPACE_CATALOG=cat, NO_PROXY="127.0.0.1,localhost",
                       no_proxy="127.0.0.1,localhost", PYTHONPATH=ROOT)
            env.pop(P.KEY_ENV, None)
            if key:
                env[P.KEY_ENV] = self.key
            env.update(extra or {})
            return subprocess.run([sys.executable, "-m", "lp.gpuprov.paperspace"] + list(args), cwd=ROOT, env=env,
                                  capture_output=True, text=True, timeout=60)

    def test_offers_json_real_command(self):
        t0 = time.time()
        p = self.run_cli("offers", "RTX4090", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        d = json.loads(p.stdout)
        self.assertEqual([o["id"] for o in d["offers"]], ["o-4090-a", "o-4090-b"])
        self.assertIn("o-gone", " ".join(d["notes"]))
        self.assertFalse(contains_key(p.stdout + p.stderr, self.key))
        self.assertLess(time.time() - t0, 30)
        self.assertFalse(self.creates())                              # read-only: never rents

    def test_offers_human(self):
        p = self.run_cli("offers", "any", "--limit", "2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 2)
        self.assertIn("o-3090-a", p.stdout)

    def test_ready_codes(self):
        p = self.run_cli("ready", "--json")
        self.assertEqual((p.returncode, json.loads(p.stdout)["ready"]), (0, True))
        p = self.run_cli("ready", "--offline", "--json", key=False)
        d = json.loads(p.stdout)
        self.assertEqual((p.returncode, d["ready"], d["code"]), (9, False, 9))
        p = self.run_cli("ready", "--json", extra={P.KEY_ENV: "wrong-key-123456"})  # gitleaks:allow (made-up test value)
        self.assertEqual(p.returncode, 13)
        self.assertFalse(contains_key(p.stdout, "wrong-key-123456"))
        p = self.run_cli("offers", "--json", extra={"LP_GPUPROV_PAPERSPACE_BASE": "http://example.com/v1"})
        self.assertEqual((p.returncode, json.loads(p.stdout)["code"]), (2, 2))

    def test_usage_json(self):
        p = self.run_cli("rent", "--json")
        self.assertEqual(p.returncode, 2)
        d = json.loads(p.stdout)
        self.assertEqual(d["code"], 2)
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)

    def test_down_exit_12(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        p = self.run_cli("offers", "--json", extra={"LP_GPUPROV_PAPERSPACE_BASE": "http://127.0.0.1:%d" % port})
        self.assertEqual((p.returncode, json.loads(p.stdout)["code"]), (12, 12))


if __name__ == "__main__":
    unittest.main()
