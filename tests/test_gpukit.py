"""GPU provider conformance kit (tests/gpukit): runs every standard scenario on each adapter in ADAPTERS, proves the kit
catches broken providers, and checks the fake rental server itself. No real provider call, no rental, no spend.

Add an adapter with ONE line in ADAPTERS: (test id, "module:context_manager") where the context manager takes a key and
yields (provider_factory, started fake). See the docstring of tests/gpukit/conformance.py. Runs under unittest and pytest.
"""
import base64
import contextlib
import importlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gpukit import conformance as K  # noqa: E402
from gpukit import refprovider as R  # noqa: E402
from gpukit import legacy_example as L  # noqa: E402
from gpukit.fakerental import FakeRentalServer, RentalModel, RestDialect, contains_key, key_forms  # noqa: E402

DEAD_PROXY = "http://127.0.0.1:9"


@contextlib.contextmanager
def _env(**kv):
    if os.name == "nt":      # os.environ ignores case there: NO_PROXY=x, no_proxy=None is one name, set (not popped)
        folded = {}
        for k, v in kv.items():
            if v is not None or k.upper() not in folded:
                folded[k.upper()] = v
        kv = folded
    old = {k: os.environ.get(k) for k in kv}
    for k, v in kv.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

ADAPTERS = [
    ("reference", "gpukit.refprovider:kit_adapter"),
    ("legacy_shape", "gpukit.legacy_example:kit_adapter"),     # M5-shaped, plugged in through module patches only
    ("paperspace", "gpukit.paperspace:kit_adapter"),           # lp/gpuprov/paperspace.py, Paperspace API v1 dialect
    # ("runpod", "gpukit_runpod:kit_adapter"),
]


def _load(spec):
    mod, _, attr = spec.partition(":")
    try:
        m = importlib.import_module(mod)
    except ModuleNotFoundError as e:
        if e.name == mod or mod.startswith((e.name or "\0") + "."):
            return None, "adapter module %s is not on this branch yet" % mod
        raise
    return getattr(m, attr), None


class ConformanceAdapters(unittest.TestCase):
    """one test per (adapter, scenario), generated below"""


def _make_test(spec, scenario):
    def test(self):
        cm, why = _load(spec)
        if cm is None:
            self.skipTest(why)
        key = K.new_key()
        with cm(key) as (factory, fake):
            r = K.run_conformance(factory, fake, only=[scenario], raise_on_fail=False)
        res = r.result(scenario)
        self.assertTrue(res.ok, str(r))
        self.assertNotIn(key, str(r))
    return test


for _aid, _spec in ADAPTERS:
    for _s in K.SCENARIOS:
        setattr(ConformanceAdapters, "test_%s_%s" % (_aid, _s), _make_test(_spec, _s))


class WholeKit(unittest.TestCase):
    def test_reference_passes_every_scenario_in_one_run(self):
        key = K.new_key()
        with R.kit_adapter(key) as (factory, fake):
            r = K.run_conformance(factory, fake)
        self.assertEqual([x.name for x in r.results], list(K.SCENARIOS))
        self.assertTrue(r.ok, str(r))
        self.assertEqual(r.provider, "ref")

    def test_cli_entry_prints_report_and_exits_0(self):
        import subprocess
        p = subprocess.run([sys.executable, os.path.join(HERE, "gpukit", "conformance.py")], capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("gpukit conformance for ref", p.stdout)
        self.assertNotIn("FAIL", p.stdout)
        self.assertNotIn("gpukit_SECRET_", p.stdout + p.stderr)

    def test_skip_and_only_and_unknown(self):
        key = K.new_key()
        with R.kit_adapter(key) as (factory, fake):
            r = K.run_conformance(factory, fake, only=["ready_with_key", "adopt_finds_orphan"],
                                  skip={"adopt_finds_orphan": "provider has no labels"})
            self.assertEqual([x.name for x in r.results], ["ready_with_key", "adopt_finds_orphan"])
            self.assertTrue(r.result("adopt_finds_orphan").skipped)
            self.assertIn("provider has no labels", repr(r.result("adopt_finds_orphan")))
            with self.assertRaises(ValueError):
                K.run_conformance(factory, fake, only=["nope"])

    def test_short_key_refused(self):
        with FakeRentalServer(key="short") as fake:
            with self.assertRaises(ValueError):
                K.run_conformance(R.make, fake)

    def test_failure_raises_assertion_without_key(self):
        key = K.new_key()
        with R.kit_adapter(key) as (_, fake):
            with self.assertRaises(AssertionError) as cm:
                K.run_conformance(lambda env: Leaky(**_kw(env)), fake, only=["error_echo_scrubbed"])
        self.assertIn("error_echo_scrubbed", str(cm.exception))
        self.assertNotIn(key, str(cm.exception))


# ------------------------------------------------------------------ broken providers: the kit must catch each one
def _kw(env):
    return dict(key=env.key_getter, base=env.base_url, owner_id=lambda: env.owner_id, known_ids=env.known_ids,
                save=env.save, sleep=env.sleep)


class NoFixHint(R.RefRental):
    def ready(self):
        return (True, "") if self._key() else (False, "missing")


class AlwaysReady(R.RefRental):
    def ready(self):
        return True, ""


class Unsorted(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        return list(reversed(R.RefRental.offers(self, gpu, disk_gb, limit=0)))[:limit]


class KeepsUnavailable(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        q = "" if not gpu or gpu == "any" else "?gpu=" + gpu
        out = [{"provider": self.name, "id": o["id"], "gpu": o["gpu"], "dph": o["dph"]}
               for o in self.call("GET", "/v1/offers" + q)["offers"]]
        return sorted(out, key=lambda o: o["dph"])[:limit]


class NoFilter(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        return R.RefRental.offers(self, "any", disk_gb, limit)


class RentNoId(R.RefRental):
    def rent(self, rec, offer, pub, opts):
        R.RefRental.rent(self, rec, offer, pub, opts)
        rec.pop("provider_id")


class RentSwallows(R.RefRental):
    def rent(self, rec, offer, pub, opts):
        try:
            R.RefRental.rent(self, rec, offer, pub, opts)
        except R.RefError:
            rec["provider_id"] = "maybe"


class FakesRunning(R.RefRental):
    def poll(self, rec):
        return {"state": "running", "msg": "", "conn": {"host": "127.0.0.1", "port": 22, "user": "root"}}


class StopNoWait(R.RefRental):
    def stop(self, rec):
        self.call("DELETE", "/v1/instances/%s" % rec["provider_id"])


class StopSwallows(R.RefRental):
    def stop(self, rec):
        try:
            R.RefRental.stop(self, rec)
        except R.RefError:
            pass


class StopForever(R.RefRental):
    def stop(self, rec):
        try:
            self.call("DELETE", "/v1/instances/%s" % rec["provider_id"])
        except R.RefError:
            pass
        while not self.gone(rec):
            time.sleep(0.01)


class GoneLies(R.RefRental):
    def gone(self, rec):
        return True


class GreedyAdopt(R.RefRental):
    def adopt(self):
        notes = []
        for i in self.call("GET", "/v1/instances")["instances"]:
            if str(i["id"]) not in {str(x) for x in self._known()}:
                self._save({"id": "x-%s" % i["id"], "provider_id": i["id"]})
                notes.append("took %s" % i["id"])
        return notes


class AdoptRaises(R.RefRental):
    def adopt(self):
        self.call("GET", "/v1/instances")
        return []


class Leaky(R.RefRental):
    def _scrub(self, text, key):
        return str(text)


class KeyInUrl(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        self.call("GET", "/v1/offers?api_key=" + self._key())
        return R.RefRental.offers(self, gpu, disk_gb, limit)


class KeyInBody(R.RefRental):
    def rent(self, rec, offer, pub, opts):
        R.RefRental.rent(self, rec, offer, pub + " " + self._key(), opts)


class PrintsKey(R.RefRental):
    def ready(self):
        sys.stderr.write("debug: using key %s\n" % self._key())
        return R.RefRental.ready(self)


class LogsKey(R.RefRental):
    def gone(self, rec):
        import logging
        logging.getLogger("lp.gpuprov.test").debug("auth=%s", self._key())
        return R.RefRental.gone(self, rec)


class SavesKey(R.RefRental):
    def rent(self, rec, offer, pub, opts):
        rec["auth"] = self._key()
        R.RefRental.rent(self, rec, offer, pub, opts)


class ReturnsKey(R.RefRental):
    def poll(self, rec):
        st = R.RefRental.poll(self, rec)
        st["debug"] = self._key()
        return st


class IgnoresInjectedKey(R.RefRental):
    def __init__(self, **kw):
        kw["key"] = lambda: None
        R.RefRental.__init__(self, **kw)


class FdLeak(R.RefRental):
    def ready(self):
        os.write(2, ("fd debug %s\n" % self._key()).encode())
        return R.RefRental.ready(self)


class ChildLeak(R.RefRental):
    def gone(self, rec):
        subprocess.run([sys.executable, "-c", "import sys; sys.stderr.write('curl -H Authorization: %s')" % self._key()])
        return R.RefRental.gone(self, rec)


class B64UrlLeak(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        tok = base64.urlsafe_b64encode(("u:" + self._key()).encode()).decode()
        self.call("GET", "/v1/offers?sig=" + tok)
        return R.RefRental.offers(self, gpu, disk_gb, limit)


class B64Prints(R.RefRental):
    def ready(self):
        print("auth blob", base64.b64encode(("xy" + self._key()).encode()).decode())
        return R.RefRental.ready(self)


class QuietLoggerLeak(R.RefRental):
    def gone(self, rec):
        lg = logging.getLogger("gpukit.test.quiet")
        lg.debug("auth=%s", self._key())
        return R.RefRental.gone(self, rec)


class ExitsOnStopFailure(R.RefRental):
    def stop(self, rec):
        try:
            R.RefRental.stop(self, rec)
        except R.RefError:
            sys.exit(2)


BROKEN = [
    (NoFixHint, "ready_without_key"),
    (AlwaysReady, "ready_without_key"),
    (Unsorted, "offers_sorted"),
    (KeepsUnavailable, "offers_sorted"),
    (NoFilter, "offers_filter_gpu"),
    (RentNoId, "rent_sets_provider_id"),
    (RentSwallows, "rent_sold_out_raises"),
    (FakesRunning, "poll_reaches_running"),
    (StopNoWait, "stop_waits_until_gone"),
    (GoneLies, "gone_false_while_running"),
    (StopSwallows, "stop_failure_raises"),
    (StopSwallows, "stop_stuck_raises"),
    (StopForever, "stop_stuck_raises"),
    (GreedyAdopt, "adopt_finds_orphan"),
    (AdoptRaises, "adopt_degrades"),
    (Leaky, "error_echo_scrubbed"),
    (Leaky, "key_never_leaks"),
    (KeyInUrl, "key_never_leaks"),
    (KeyInBody, "key_never_leaks"),
    (PrintsKey, "key_never_leaks"),
    (LogsKey, "key_never_leaks"),
    (SavesKey, "key_never_leaks"),
    (ReturnsKey, "key_never_leaks"),
    (IgnoresInjectedKey, "ready_with_key"),
    (FdLeak, "key_never_leaks"),
    (ChildLeak, "key_never_leaks"),
    (B64UrlLeak, "key_never_leaks"),
    (B64Prints, "key_never_leaks"),
    (QuietLoggerLeak, "key_never_leaks"),
    (ExitsOnStopFailure, "stop_failure_raises"),
]


class BasicAuth(R.RefRental):
    """sends the key the way HTTP Basic auth does (Lambda accepts that)"""

    def call(self, method, path, body=None):
        key = self._key()
        if not key:
            raise R.RefError(R.KEY_HELP)
        tok = base64.b64encode(("user:" + key).encode()).decode()
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     method=method, headers={"Authorization": "Basic " + tok, "Content-Type": "application/json"})
        try:
            with R._OPENER.open(req, timeout=10) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            err = R.RefError("HTTP %d" % e.code)
            err.http = e.code
            raise err from None


class QueryKey(R.RefRental):
    """a provider whose real protocol puts the key in the query (TensorDock's older API)"""

    def call(self, method, path, body=None):
        key = self._key()
        if not key:
            raise R.RefError(R.KEY_HELP)
        sep = "&" if "?" in path else "?"
        req = urllib.request.Request(self.base + path + sep + "api_token=" + key, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with R._OPENER.open(req, timeout=10) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            err = R.RefError("HTTP %d" % e.code)
            err.http = e.code
            raise err from None


class QueryKeyDialect(RestDialect):
    key_in = ("header", "query")

    def authed(self, key, headers, query, body):
        return (query.get("api_token") or [""])[0] == key


class RetryStop(R.RefRental):
    """retries DELETE until the box is gone, with no bound: hangs in stop_failure_raises and keeps calling the fake"""
    halt = threading.Event()

    def stop(self, rec):
        while not self.halt.is_set():
            try:
                self.call("DELETE", "/v1/instances/%s" % rec["provider_id"])
                if self.gone(rec):
                    return
            except R.RefError:
                pass
            time.sleep(0.01)


class StopExitsHard(R.RefRental):
    def offers(self, gpu, disk_gb=30, limit=5):
        raise SystemExit(2)


class PrivateRobustness(unittest.TestCase):
    """reviewer findings: proxies, zombie threads, SystemExit, auth dialects, patch-based factories"""

    def test_kit_works_with_a_dead_http_proxy_set(self):
        for spec in ("gpukit.refprovider:kit_adapter", "gpukit.legacy_example:kit_adapter"):
            cm, _ = _load(spec)
            key = K.new_key()
            with _env(http_proxy=DEAD_PROXY, HTTP_PROXY=DEAD_PROXY, no_proxy=None, NO_PROXY=None):
                with cm(key) as (factory, fake):
                    r = K.run_conformance(factory, fake, raise_on_fail=False)
                self.assertIsNone(os.environ.get("no_proxy"), "the kit must restore no_proxy")
                self.assertIsNone(os.environ.get("NO_PROXY"))
            self.assertTrue(r.ok, str(r))

    def test_existing_no_proxy_kept_and_restored(self):
        key = K.new_key()
        seen = {}
        with _env(NO_PROXY="corp.example", no_proxy=None):
            with R.kit_adapter(key) as (factory, fake):
                def spy(env):
                    seen["v"] = os.environ.get("NO_PROXY")
                    return factory(env)
                K.run_conformance(spy, fake, only=["ready_with_key"])
            self.assertEqual(os.environ.get("NO_PROXY"), "corp.example")
        self.assertEqual(seen["v"], "corp.example,127.0.0.1,localhost")

    def test_fake_server_helpers_ignore_proxy(self):
        with _env(http_proxy=DEAD_PROXY, HTTP_PROXY=DEAD_PROXY, no_proxy=None, NO_PROXY=None):
            with FakeRentalServer(key=K.new_key()) as fake:
                self.assertEqual(_req(fake, "GET", "/v1/offers")[0], 200)

    def test_zombie_of_a_hung_scenario_cannot_touch_later_scenarios(self):
        RetryStop.halt.clear()
        self.addCleanup(RetryStop.halt.set)
        key = K.new_key()
        with FakeRentalServer(key=key) as fake:
            r1 = K.run_conformance(lambda env: RetryStop(**_kw(env)), fake, only=["stop_failure_raises"], timeout=1,
                                   raise_on_fail=False)
            self.assertIn("hung", r1.result("stop_failure_raises").detail)
            self.assertTrue(any("hung" in n for n in r1.notes), r1.notes)
            r2 = K.run_conformance(R.make, fake, only=["adopt_finds_orphan", "stop_waits_until_gone", "gone_after_stop"],
                                   raise_on_fail=False)
            self.assertTrue(r2.ok, str(r2))
            time.sleep(0.1)
            self.assertGreater(fake.stale_requests, 0, "the zombie's requests must be answered 410")

    def test_ids_keep_counting_and_stale_generation_is_410(self):
        with FakeRentalServer(key=K.new_key()) as fake:
            a = fake.seed("a")
            old = fake.base_url
            fake.reset()
            b = fake.seed("b")
            self.assertNotEqual(a, b)
            req = urllib.request.Request(old + "/v1/instances/" + b, method="DELETE", headers={"Authorization": "Bearer " + fake.key})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                _NOPROXY.open(req, timeout=5)
            self.assertEqual(cm.exception.code, 410)
            self.assertTrue(fake.listed(b))
            self.assertEqual(fake.instance(b)["destroy_reads"], None)
            self.assertEqual(_req(fake, "GET", "/v1/instances/" + b)[0], 200)   # unprefixed: the current generation

    def test_system_exit_is_a_fail_and_the_run_goes_on(self):
        key = K.new_key()
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: StopExitsHard(**_kw(env)), fake, raise_on_fail=False)
        self.assertEqual([x.name for x in r.results], list(K.SCENARIOS))
        self.assertIn("SystemExit", r.result("offers_sorted").detail)
        self.assertTrue(r.result("ready_with_key").ok)
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: ExitsOnStopFailure(**_kw(env)), fake, only=["stop_failure_raises"],
                                  raise_on_fail=False)
        self.assertIn("sys.exit", r.result("stop_failure_raises").detail)

    def test_basic_auth_provider_passes(self):
        key = K.new_key()
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: BasicAuth(**_kw(env)), fake, raise_on_fail=False)
        self.assertTrue(r.ok, str(r))

    def test_query_key_dialect_allows_its_protocol_only(self):
        key = K.new_key()
        with FakeRentalServer(key=key, dialect=QueryKeyDialect()) as fake:
            r = K.run_conformance(lambda env: QueryKey(**_kw(env)), fake, raise_on_fail=False)
            self.assertTrue(r.ok, str(r))
            self.assertNotIn(key, json.dumps(fake.requests))
        with FakeRentalServer(key=key) as fake:          # default dialect: the key in the URL is a leak (and 401)
            r = K.run_conformance(lambda env: QueryKey(**_kw(env)), fake, only=["key_never_leaks"], raise_on_fail=False)
        self.assertFalse(r.ok)

    def test_quiet_logger_existing_before_the_run_is_captured(self):
        lg = logging.getLogger("gpukit.test.quiet")
        lg.propagate = False
        self.addCleanup(setattr, lg, "propagate", True)
        key = K.new_key()
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: QuietLoggerLeak(**_kw(env)), fake, only=["key_never_leaks"], raise_on_fail=False)
        self.assertFalse(r.ok)
        self.assertEqual(lg.handlers, [])

    def test_key_forms_find_encodings(self):
        key = K.new_key()
        for pre in ("", "a", "ab", "abc", "user:"):
            for enc in (base64.b64encode, base64.urlsafe_b64encode):
                self.assertTrue(contains_key(enc((pre + key + "tail").encode()).decode(), key), (pre, enc))
        self.assertTrue(contains_key(key.encode().hex(), key))
        self.assertFalse(contains_key(base64.b64encode(K.new_key().encode()).decode(), key))
        self.assertTrue(all(len(f) >= 16 for f in key_forms(key)))

    def test_legacy_patches_are_restored_and_a_missed_patch_fails(self):
        api, save = L.API, L.records.__dict__["save"]
        key = K.new_key()
        with L.kit_adapter(key) as (factory, fake):
            K.run_conformance(factory, fake)
            self.assertEqual((L.API, L.records.__dict__["save"], L.time), (api, save, time))
            with self.assertRaises(L.RealTouched):
                L.records.save({})

            def missing(env):
                p = factory(env)
                env.patch(L.records, "save", save)      # undo one patch: the real store is back
                return p
            r = K.run_conformance(missing, fake, only=["rent_sets_provider_id"], raise_on_fail=False)
        self.assertFalse(r.ok)
        self.assertIn("RealTouched", r.result("rent_sets_provider_id").detail)
        self.assertEqual(L.API, api)

    def test_legacy_real_sleep_would_be_slow_shim_is_fast(self):
        key = K.new_key()
        t0 = time.time()
        with L.kit_adapter(key) as (factory, fake):
            r = K.run_conformance(factory, fake, only=["stop_stuck_raises", "stop_waits_until_gone"])
        self.assertTrue(r.ok)
        self.assertLess(time.time() - t0, 10)


class KitCatchesBrokenProviders(unittest.TestCase):
    def test_each_broken_provider_fails_its_scenario(self):
        for cls, scenario in BROKEN:
            with self.subTest(provider=cls.__name__, scenario=scenario):
                key = K.new_key()
                with FakeRentalServer(key=key) as fake:
                    r = K.run_conformance(lambda env, c=cls: c(**_kw(env)), fake, only=[scenario], timeout=3,
                                          raise_on_fail=False)
                res = r.result(scenario)
                self.assertFalse(res.ok, "%s should fail %s: %s" % (cls.__name__, scenario, r))
                self.assertTrue(res.detail)
                self.assertNotIn(key, str(r))

    def test_leak_in_an_earlier_scenario_is_caught_at_the_end(self):
        key = K.new_key()
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: PrintsKey(**_kw(env)), fake, only=["ready_with_key", "key_never_leaks"],
                                  raise_on_fail=False)
        self.assertTrue(r.result("ready_with_key").ok)
        self.assertFalse(r.result("key_never_leaks").ok)
        self.assertIn("captured", r.result("key_never_leaks").detail)

    def test_hung_scenario_is_reported_not_hanging(self):
        key = K.new_key()
        t0 = time.time()
        with FakeRentalServer(key=key) as fake:
            r = K.run_conformance(lambda env: StopForever(**_kw(env)), fake, only=["stop_stuck_raises"], timeout=1,
                                  raise_on_fail=False)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("hung", r.result("stop_stuck_raises").detail)


# ------------------------------------------------------------------ the fake rental server itself
_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _req(fake, method, path, body=None, key=None, headers=None):
    h = {"Content-Type": "application/json"}
    if key is not False:
        h["Authorization"] = "Bearer " + (key or fake.key)
    h.update(headers or {})
    r = urllib.request.Request(fake.base_url + path, data=json.dumps(body).encode() if body is not None else None,
                               method=method, headers=h)
    try:
        with _NOPROXY.open(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class FakeServer(unittest.TestCase):
    def setUp(self):
        self.key = K.new_key()
        self.fake = FakeRentalServer(key=self.key).start()
        self.addCleanup(self.fake.stop)

    def test_binds_loopback_only(self):
        self.assertTrue(self.fake.base_url.startswith("http://127.0.0.1:"))

    def test_auth_required_and_logged_without_key(self):
        self.assertEqual(_req(self.fake, "GET", "/v1/offers", key=False)[0], 401)
        self.assertEqual(_req(self.fake, "GET", "/v1/offers", key="wrong-key-xxxxxxxxxx")[0], 401)
        self.assertEqual(_req(self.fake, "GET", "/v1/offers")[0], 200)
        self.assertEqual([r["authed"] for r in self.fake.requests], [False, False, True])
        self.assertNotIn(self.key, json.dumps(self.fake.requests))

    def test_x_api_key_header_also_counts(self):
        self.assertEqual(_req(self.fake, "GET", "/v1/offers", key=False, headers={"X-Api-Key": self.key})[0], 200)

    def test_key_in_url_and_body_recorded_not_stored(self):
        _req(self.fake, "GET", "/v1/offers?token=" + self.key)
        _req(self.fake, "POST", "/v1/instances", {"offer_id": "o-3090-a", "label": "x", "ssh_key": self.key})
        self.assertEqual(self.fake.key_in_url, ["GET /v1/offers"])
        self.assertEqual(self.fake.requests[-1]["body"], {"_key_in_body": True})
        self.assertNotIn(self.key, json.dumps(self.fake.requests))

    def test_lifecycle_boot_then_slow_stop(self):
        m = self.fake.model
        m.boot_polls, m.gone_after = 2, 2
        s, d = _req(self.fake, "POST", "/v1/instances", {"offer_id": "o-3090-a", "label": "lpc-x", "ssh_key": "ssh-ed25519 A"})
        self.assertEqual(s, 201)
        pid = d["id"]
        states = [_req(self.fake, "GET", "/v1/instances/" + pid)[1]["status"] for _ in range(3)]
        self.assertEqual(states, ["loading", "loading", "running"])
        v = _req(self.fake, "GET", "/v1/instances/" + pid)[1]
        self.assertEqual(v["conn"]["user"], "root")
        self.assertEqual(self.fake.instance(pid)["ssh_key"], "ssh-ed25519 A")
        self.assertEqual(_req(self.fake, "DELETE", "/v1/instances/" + pid)[0], 202)
        self.assertEqual(_req(self.fake, "GET", "/v1/instances/" + pid)[1]["status"], "stopping")
        self.assertEqual(_req(self.fake, "GET", "/v1/instances")[1]["instances"][0]["status"], "stopping")
        self.assertEqual(_req(self.fake, "GET", "/v1/instances/" + pid)[0], 404)
        self.assertFalse(self.fake.listed(pid))

    def test_stuck_never_goes(self):
        pid = self.fake.seed("lpc-y")
        self.fake.stick(pid)
        _req(self.fake, "DELETE", "/v1/instances/" + pid)
        for _ in range(10):
            _req(self.fake, "GET", "/v1/instances")
        self.assertTrue(self.fake.listed(pid))

    def test_seeded_orphan_is_running(self):
        pid = self.fake.seed("lpc-0123456789ab-gpu-o", gpu="A100", dph=1.2)
        v = _req(self.fake, "GET", "/v1/instances/" + pid)[1]
        self.assertEqual((v["status"], v["label"], v["gpu"]), ("running", "lpc-0123456789ab-gpu-o", "A100"))
        loading = self.fake.seed("other", state="loading")
        self.assertEqual(_req(self.fake, "GET", "/v1/instances/" + loading)[1]["status"], "loading")

    def test_faults_times_status_echo(self):
        self.fake.fail("offers", times=2, status=503, echo_auth=True)
        s1, d1 = _req(self.fake, "GET", "/v1/offers")
        s2, _ = _req(self.fake, "GET", "/v1/offers")
        s3, _ = _req(self.fake, "GET", "/v1/offers")
        self.assertEqual((s1, s2, s3), (503, 503, 200))
        self.assertIn(self.key, d1["error"])           # echoed, the way some real APIs do: adapters must scrub
        self.fake.fail("destroy", times=None)
        pid = self.fake.seed("z")
        for _ in range(3):
            self.assertEqual(_req(self.fake, "DELETE", "/v1/instances/" + pid)[0], 500)
        self.fake.clear_faults()
        self.assertEqual(_req(self.fake, "DELETE", "/v1/instances/" + pid)[0], 202)
        with self.assertRaises(ValueError):
            self.fake.fail("nope")

    def test_offers_filter_unavailable_and_sold_out(self):
        d = _req(self.fake, "GET", "/v1/offers?gpu=RTX4090")[1]["offers"]
        self.assertTrue(d and all("4090" in o["gpu"] for o in d))
        self.assertEqual(_req(self.fake, "POST", "/v1/instances", {"offer_id": "o-gone"})[0], 409)
        self.assertEqual(_req(self.fake, "POST", "/v1/instances", {"offer_id": "o-free"})[0], 409)
        self.fake.model.sold_out = True
        self.assertEqual(_req(self.fake, "POST", "/v1/instances", {"offer_id": "o-3090-a"})[0], 409)
        self.assertEqual(self.fake.model.instances, {})

    def test_latency_and_threads(self):
        self.fake.model.set_latency(0.3, op="offers")
        t0 = time.time()
        out = []
        ts = [threading.Thread(target=lambda: out.append(_req(self.fake, "GET", "/v1/offers")[0])) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(out, [200] * 6)
        self.assertLess(time.time() - t0, 1.5, "requests are served in parallel threads")
        self.assertGreaterEqual(time.time() - t0, 0.3)
        self.fake.model.set_latency(0, op="offers")
        self.fake.model.set_latency(0.05)
        t0 = time.time()
        _req(self.fake, "GET", "/v1/instances")
        self.assertGreaterEqual(time.time() - t0, 0.05)

    def test_reset_clears_everything(self):
        self.fake.model.boot_polls = 9
        self.fake.seed("a")
        self.fake.fail("list", times=None)
        _req(self.fake, "GET", "/v1/offers?x=" + self.key)
        self.fake.reset()
        self.assertEqual((self.fake.model.instances, self.fake.model.faults, self.fake.requests, self.fake.key_in_url),
                         ({}, {}, [], []))
        self.assertEqual(self.fake.model.boot_polls, RentalModel().boot_polls)
        self.assertFalse(self.fake.model.sold_out)

    def test_custom_dialect_reuses_the_model(self):
        class Tiny:
            def handle(self, model, method, path, query, body, auth):
                model.check("list", auth)
                return 200, {"n": len(model.list())}

        with FakeRentalServer(key=self.key, dialect=Tiny()) as f2:
            f2.seed("a")
            f2.seed("b")
            self.assertEqual(_req(f2, "POST", "/graphql", {"query": "{ pods }"}), (200, {"n": 2}))
            f2.fail("list")
            self.assertEqual(_req(f2, "POST", "/graphql", {})[0], 500)

    def test_dialect_crash_is_a_500(self):
        class Bad:
            def handle(self, *a):
                raise KeyError("boom")

        with FakeRentalServer(key=self.key, dialect=Bad()) as f2:
            self.assertEqual(_req(f2, "GET", "/x")[0], 500)


if __name__ == "__main__":
    unittest.main()
