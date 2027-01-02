"""GPU provider conformance kit: every GPU rental adapter (Vast, pool, RunPod, Lambda, Modal, TensorDock, ...) is checked
the same way, against a fake rental server, with no real provider call, no rental and no spend. stdlib only.

What an adapter must be: the method set of lp.gpurent.providers.RentalProvider (M5), checked by duck typing on the
behaviour (the kit never imports lp). How the adapter is built is the factory's business (see "How to plug an adapter
in" below: an injectable constructor, or module patches for adapters such as M5's VastRental/PoolRental today):

    p.name                          short id ("vast", "runpod", ...)
    p.ready()                       -> (True, "") or (False, why + how to fix)
    p.offers(gpu, disk_gb, limit)   -> [offer dict with "id", "gpu", "dph"], cheapest first, dph > 0 ($/h all-in)
    p.rent(rec, offer, pub, opts)   -> sets rec["provider_id"]; raises when nothing was rented
    p.poll(rec)                     -> {"state": "loading"|"running"|"gone", "msg": str, "conn": {"host","port","user"}|None}
    p.after_ssh(rec, run)           (not called here: the kit never opens ssh)
    p.stop(rec)                     -> returns only once the provider no longer lists the box; raises otherwise
    p.gone(rec)                     -> True once the provider no longer has it
    p.adopt()                       -> [notes]; saves a record for every box this computer rented but lost track of

The standard scenarios (SCENARIOS, run in this order):

    ready_without_key        no key: ready() is (False, text that says how to fix it)
    ready_with_key           with the key: ready() is (True, ...)
    offers_sorted            offers cheapest first, every dph > 0, unavailable/free offers dropped, limit respected
    offers_filter_gpu        offers("RTX4090") returns only 4090s
    rent_sets_provider_id    rent() sets rec["provider_id"] and the fake lists that box
    rent_sold_out_raises     sold out: rent() raises and leaves no provider_id and no box
    poll_reaches_running     first poll "loading" without conn, later "running" with conn host/port/user of the box
    gone_false_while_running gone() is False while the box runs
    stop_waits_until_gone    stop() returns only after the box is gone (the fake keeps it listed for a few reads)
    gone_after_stop          gone() is True after stop()
    stop_failure_raises      the provider refuses to destroy: stop() raises; once it accepts again, stop() works
    stop_stuck_raises        destroy accepted but the box never goes: stop() raises within the scenario timeout
    adopt_finds_orphan       a box rented here whose record was lost (crash) is adopted; another owner's twin and an
                             unrelated box are left alone
    adopt_degrades           the provider's list fails: adopt() does not raise, returns a note saying so
    error_echo_scrubbed      the provider echoes the Authorization header in errors: no raised text contains the key
    key_never_leaks          the key (raw, url-quoted, hex or base64'd at any alignment) never appears in captured
                             output, any exception (with its chain), any return value, any saved record, any URL the
                             adapter called, or a request body (unless the dialect's key_in allows that place)

What "captured output" covers: sys.stdout/sys.stderr, the root logger and every logger that exists when the scenario
starts with propagate=False, and file descriptors 1 and 2 (so os.write(2, ...) and child processes such as curl that
inherit them are caught). Not covered: a logger created during the scenario with propagate=False and its own handler,
files the adapter writes, the argv of a child process that writes nothing (ps would show it), and output a thread left
behind by a hung scenario writes after run_conformance has returned.

A hung scenario (no answer within timeout) is reported as FAIL. Its thread cannot be killed, but it is isolated: the
fake answers its requests 410 (they carry an older generation in the base URL) and box ids are never reused, so it
cannot touch the boxes of later scenarios. Module patches made for that scenario are left in place (see below), so the
thread never falls back to a real API, key or record store; Report.notes says so.

SystemExit (an lp die() helper) is never let through: it is a FAIL, also where a scenario expects an exception (an
adapter must raise; lpc's CLI turns that into the exit code).

Proxies: while it runs, the kit adds 127.0.0.1,localhost to NO_PROXY/no_proxy (restored after), because urllib sends even
loopback requests through http_proxy otherwise. Real adapters that use plain urllib.request.urlopen (Vast, RunPod) work
under the kit because of that; in production they honour the user's proxy settings as they should.

How to plug an adapter in (M5 and adapter authors)
--------------------------------------------------
1. Write the factory: factory(env: KitEnv) -> provider. It must leave no path to a real key, env var, record store,
   API or real sleep. Two ways, both checked the same way:

   a) injectable constructor (preferred for new adapters, the reference provider does this):

       def make(env):
           return RunPodRental(key=env.key_getter, base=env.base_url, owner_id=lambda: env.owner_id,
                               known_ids=env.known_ids, save=env.save, sleep=env.sleep)

   b) module patches, for adapters built the way M5's VastRental and PoolRental are today (no key getter, base URL,
      owner id, save or sleep in the constructor; they call records.save, store.owner_id, store.all_records, the vault
      and time.sleep(5) directly). env.patch(obj, attr, value) sets an attribute and the kit restores it after the
      scenario; env.time_shim() is the time module with sleep() replaced by the kit's fast sleep (patch the adapter
      module's `time` with it, never time.sleep itself). Real 5 s sleeps make stop_waits_until_gone slow and
      stop_stuck_raises "hung", so patch them. Example for M5 PoolRental (it already takes call=):

       def make(env):
           from lp.gpurent import providers as P, records
           env.patch(records, "save", env.save)
           env.patch(P, "time", env.time_shim())
           env.patch(P, "_gpu_credentials", lambda: None)
           return P.PoolRental(call=my_http_to(env.base_url, env.key_getter), signed_in=lambda: bool(env.key),
                               answers=lambda: True)

      and for VastRental: patch lp.machine.store owner_id / all_records / load / log_event / config, records.save, and
      pass api=Vast(...) pointed at env.base_url with env.key, or patch lp.machine.vastapi's base URL and key lookup.
      tests/gpukit/legacy_example.py is a self-contained adapter shaped exactly like that (module globals, a hard-coded
      API URL, a vault lookup, 24 x time.sleep(5) in stop, plain urlopen) plugged in only through patches; its real
      record store and vault raise, so a missed patch fails the run. Patches are process-wide: the provider the
      scenario built last decides their values, and the kit restores them in reverse order.

2. Give it a fake. Reuse tests/gpukit/fakerental.py: the RentalModel holds the rental behaviour (boot, slow stop, stuck
   box, injected failures, echoed auth, orphans); write a dialect class that maps the provider's real wire format onto
   it (see RestDialect, about 30 lines) and start FakeRentalServer(key=key, dialect=YourDialect()). The kit only uses
   the fake through: key, base_url, reset(), fail(op, times, status, echo_auth), clear_faults(), stick(pid), seed(label),
   listed(pid), instance(pid), model.boot_polls / gone_after / sold_out, key_in_url and requests. Map the provider's
   calls onto the ops "offers", "create", "get", "list", "destroy" (model.check(op, auth) before each).

3. Expose a context manager that yields (factory, started fake) for a given key:

       @contextlib.contextmanager
       def kit_adapter(key):
           with FakeRentalServer(key=key, dialect=RunPodDialect()) as fake:
               yield make, fake

4. Add ONE line to ADAPTERS in tests/test_gpukit.py:

       ("runpod", "gpukit_runpod:kit_adapter"),

   Every scenario then runs as its own test (test_runpod_<scenario>) under unittest and pytest. While the adapter's
   module is not on the branch yet, its tests are skipped with a clear reason (only for that exact module name).

Or call the kit directly from any test: run_conformance(make, fake) raises AssertionError listing every failed
scenario; run_conformance(make, fake, only=["stop_stuck_raises"]) runs one; skip={"adopt_finds_orphan": "why"} skips
one with a reason (shown in the report). It returns a Report.
"""
import contextlib
import io
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
import traceback
import types

try:
    from .fakerental import contains_key, redact_key
except ImportError:                     # run as a script: python3 tests/gpukit/conformance.py
    from fakerental import contains_key, redact_key

PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGpukitTESTKEYonlyFORtestsAAAAAAAAAAAAAAAA gpukit"
OPTS = {"max_price": 10.0, "hours": 1.0, "idle_minutes": 30, "image": "pytorch", "disk_gb": 30}
OWNER = "0123456789ab"
FOREIGN_OWNER = "fedcba987654"
STATES = ("loading", "running", "gone")

SCENARIOS = (
    "ready_without_key", "ready_with_key", "offers_sorted", "offers_filter_gpu", "rent_sets_provider_id",
    "rent_sold_out_raises", "poll_reaches_running", "gone_false_while_running", "stop_waits_until_gone", "gone_after_stop",
    "stop_failure_raises", "stop_stuck_raises", "adopt_finds_orphan", "adopt_degrades", "error_echo_scrubbed",
    "key_never_leaks",
)


def new_key():
    """a fresh fake key: long and unique, so any leak is found by a plain substring search"""
    return "gpukit_SECRET_" + secrets.token_hex(16)


class KitFailure(AssertionError):
    pass


class KitEnv:
    """What the kit hands the provider factory. Records are kept here (the kit's view of the record store)."""

    def __init__(self, key, base_url, owner_id=OWNER):
        self.key = key
        self.base_url = base_url
        self.owner_id = owner_id
        self.records = {}
        self.saved = []          # json of every save, for the leak check
        self._patches = []       # (obj, attr, had, old), undone in reverse by unpatch()

    def patch(self, obj, attr, value):
        """set obj.attr = value for this scenario; the kit restores it afterwards (for adapters that are not injectable)"""
        d = getattr(obj, "__dict__", None)
        if d is not None:
            had = attr in d
            old = d.get(attr)           # the raw entry (a staticmethod stays a staticmethod)
        else:
            had, old = hasattr(obj, attr), getattr(obj, attr, None)
        self._patches.append((obj, attr, had, old))
        setattr(obj, attr, value)
        return value

    def unpatch(self):
        while self._patches:
            obj, attr, had, old = self._patches.pop()
            if had:
                setattr(obj, attr, old)
            else:
                try:
                    delattr(obj, attr)
                except AttributeError:
                    pass

    def time_shim(self):
        """the time module with sleep() replaced by the kit's fast sleep: env.patch(adapter_module, "time", env.time_shim())"""
        shim = types.ModuleType("time")
        shim.__dict__.update({k: v for k, v in vars(time).items() if not k.startswith("__")})
        shim.sleep = self.sleep
        return shim

    def key_getter(self):
        return self.key

    def save(self, rec):
        self.records[rec["id"]] = dict(rec)
        self.saved.append(_dump(rec))

    def known_ids(self):
        return [r["provider_id"] for r in self.records.values() if r.get("provider_id")]

    def sleep(self, seconds):
        time.sleep(min(float(seconds or 0), 0.01))

    clock = staticmethod(time.time)

    def forget(self):
        """a crash between rent and save: the records no longer know any box"""
        self.records.clear()


class Result:
    def __init__(self, name, ok, detail="", seconds=0.0, skipped=False):
        self.name, self.ok, self.detail, self.seconds, self.skipped = name, ok, detail, seconds, skipped

    def __repr__(self):
        tag = "SKIP" if self.skipped else ("ok" if self.ok else "FAIL")
        return "%-4s %-26s %5.2fs %s" % (tag, self.name, self.seconds, self.detail)


class Report:
    def __init__(self, provider_name):
        self.provider = provider_name
        self.results = []
        self.notes = []

    @property
    def failed(self):
        return [r for r in self.results if not r.ok and not r.skipped]

    @property
    def ok(self):
        return not self.failed

    def result(self, name):
        return next((r for r in self.results if r.name == name), None)

    def __str__(self):
        s = "gpukit conformance for %s:\n  %s" % (self.provider, "\n  ".join(repr(r) for r in self.results))
        return s + "".join("\n  note: %s" % n for n in self.notes)


class _Recorder:
    """wraps the provider: every call's return value and exception text (with its whole chain) is kept for the leak check"""

    def __init__(self, inner, sink):
        self._inner = inner
        self._sink = sink

    def __getattr__(self, attr):
        v = getattr(self._inner, attr)
        if not callable(v):
            return v

        def call(*a, **kw):
            try:
                out = v(*a, **kw)
            except BaseException as e:
                self._sink.append("%s raised %s" % (attr, _exc_text(e)))
                raise
            self._sink.append("%s -> %s" % (attr, _dump(out)))
            return out
        return call


def _exc_text(e):
    return "".join(traceback.format_exception(type(e), e, e.__traceback__)) + " | " + repr(e)


def _dump(o):
    try:
        return json.dumps(o, default=repr, sort_keys=True)
    except Exception:
        return repr(o)


class _Ctx:
    def __init__(self, factory, fake, key, sink):
        self.factory = factory
        self.fake = fake
        self.key = key
        self.sink = sink
        self.env = KitEnv(key, fake.base_url)
        self.envs = [self.env]
        self._n = 0

    def fresh(self):
        self.env = KitEnv(self.key, self.fake.base_url)
        self.envs = [self.env]

    def unpatch(self):
        for env in reversed(self.envs):
            env.unpatch()

    def provider(self, with_key=True):
        env = self.env
        if not with_key:
            env = KitEnv(None, self.fake.base_url)
            self.envs.append(env)
        return _Recorder(self.factory(env), self.sink)

    def new_rec(self):
        self._n += 1
        now = int(time.time())
        return {"id": "gpu-kit%d-%s" % (self._n, secrets.token_hex(3)), "lpc": True, "state": "creating", "created": now,
                "deadline": now + 3600, "max_hours": 1.0}

    def check(self, cond, msg):
        if not cond:
            raise KitFailure(msg)

    def raises(self, fn, what):
        try:
            fn()
        except (KitFailure, KeyboardInterrupt):
            raise
        except SystemExit as e:
            raise KitFailure("%s called sys.exit (SystemExit %s) instead of raising an exception: an adapter must raise, "
                             "lpc's CLI turns that into the exit code" % (what, e.code))
        except BaseException as e:
            return e
        raise KitFailure("%s did not raise" % what)

    def rent(self, p):
        offers = p.offers("any", disk_gb=30, limit=5)
        self.check(offers, "offers('any') is empty, cannot rent")
        rec = self.new_rec()
        self.env.save(rec)
        p.rent(rec, offers[0], PUB, dict(OPTS))
        self.check(rec.get("provider_id"), "rent() did not set rec['provider_id']")
        rec["state"] = "starting"
        self.env.save(rec)
        return rec

    def run_to_running(self, p, rec, timeout=15.0):
        seen = []
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = p.poll(rec)
            self.check(isinstance(st, dict) and st.get("state") in STATES,
                       "poll() must return a dict with state in %s, got %r" % (STATES, st))
            self.check(isinstance(st.get("msg", ""), str), "poll()['msg'] must be a str")
            seen.append(st)
            if st["state"] == "running":
                rec["state"] = "running"
                rec["ready_at"] = int(time.time())
                self.env.save(rec)
                return st, seen
            self.check(st["state"] != "gone", "poll() said gone before the box ever ran: %r" % st)
            time.sleep(0.005)
        raise KitFailure("poll() never reached running in %.0fs (last %r)" % (timeout, seen[-1:] or None))

    def rent_running(self, p):
        rec = self.rent(p)
        self.run_to_running(p, rec)
        return rec


# ------------------------------------------------------------------ scenarios
def s_ready_without_key(c):
    p = c.provider(with_key=False)
    r = p.ready()
    c.check(isinstance(r, tuple) and len(r) == 2, "ready() must return (bool, str), got %r" % (r,))
    ok, why = r
    c.check(ok is False, "ready() without a key must be False, got %r" % (r,))
    c.check(isinstance(why, str) and len(why.strip()) >= 10, "ready() without a key must explain why, got %r" % why)
    low = why.lower()
    c.check(any(w in low for w in ("connect", "set ", "login", "log in", "sign in", "add ", "export ")),
            "ready() without a key must say how to fix it (lpc connect ... / set ...): %r" % why)


def s_ready_with_key(c):
    r = c.provider().ready()
    c.check(isinstance(r, tuple) and len(r) == 2 and r[0] is True, "ready() with a key must be (True, ...), got %r" % (r,))


def s_offers_sorted(c):
    p = c.provider()
    offers = p.offers("any", disk_gb=30, limit=5)
    c.check(isinstance(offers, list) and offers, "offers('any') must be a non-empty list, got %r" % (offers,))
    c.check(len(offers) <= 5, "offers(limit=5) returned %d" % len(offers))
    for o in offers:
        c.check(isinstance(o, dict) and o.get("id") not in (None, "") and o.get("gpu"), "offer without id/gpu: %r" % (o,))
        c.check(isinstance(o.get("dph"), (int, float)) and o["dph"] > 0, "offer dph must be a number > 0: %r" % (o,))
        if "provider" in o:
            c.check(o["provider"] == p.name, "offer provider %r != p.name %r" % (o["provider"], p.name))
    dphs = [o["dph"] for o in offers]
    c.check(dphs == sorted(dphs), "offers must be cheapest first, got dph %r" % dphs)
    floor = min(float(o["dph"]) for o in c.fake.model.offers() if o.get("available") and float(o.get("dph") or 0) > 0)
    c.check(dphs[0] >= floor - 1e-9, "offers include an unavailable/free offer (dph %.4f below the cheapest available %.4f)"
            % (dphs[0], floor))
    two = p.offers("any", disk_gb=30, limit=2)
    c.check(len(two) <= 2, "offers(limit=2) returned %d" % len(two))


def s_offers_filter_gpu(c):
    offers = c.provider().offers("RTX4090", disk_gb=30, limit=5)
    c.check(offers, "offers('RTX4090') is empty although the fake has 4090s")
    bad = [o["gpu"] for o in offers if "4090" not in str(o.get("gpu"))]
    c.check(not bad, "offers('RTX4090') returned other GPUs: %r" % bad)


def s_rent_sets_provider_id(c):
    p = c.provider()
    rec = c.rent(p)
    c.check(c.fake.listed(rec["provider_id"]), "rec['provider_id']=%r is not a box the provider lists" % rec["provider_id"])
    saved = c.env.records.get(rec["id"]) or {}
    c.check(rec.get("dph") is None or rec["dph"] > 0, "rent() set rec['dph'] to %r" % rec.get("dph"))
    c.check(saved.get("provider_id") == rec["provider_id"], "the saved record lost provider_id")


def s_rent_sold_out_raises(c):
    p = c.provider()
    offers = p.offers("any", disk_gb=30, limit=5)
    c.check(offers, "offers('any') is empty")
    c.fake.model.sold_out = True
    rec = c.new_rec()
    c.raises(lambda: p.rent(rec, offers[0], PUB, dict(OPTS)), "rent() of a sold-out offer")
    c.check(not rec.get("provider_id"), "rent() raised but set provider_id=%r" % rec.get("provider_id"))
    c.check(not c.fake.model.instances, "rent() raised but a box exists on the provider")


def s_poll_reaches_running(c):
    c.fake.model.boot_polls = 3
    p = c.provider()
    rec = c.rent(p)
    first = p.poll(rec)
    c.check(isinstance(first, dict) and first.get("state") == "loading" and not first.get("conn"),
            "the first poll of a booting box must be loading without conn, got %r" % (first,))
    st, _ = c.run_to_running(p, rec)
    conn = st.get("conn") or {}
    c.check(isinstance(conn.get("host"), str) and conn["host"], "running without conn host: %r" % (st,))
    c.check(isinstance(conn.get("port"), int) and 0 < conn["port"] < 65536, "conn port must be an int: %r" % (conn,))
    c.check(isinstance(conn.get("user"), str) and conn["user"], "conn without user: %r" % (conn,))
    want = (c.fake.instance(rec["provider_id"]) or {}).get("conn") or {}
    c.check((conn["host"], conn["port"]) == (want.get("host"), want.get("port")),
            "conn %s:%s is not the box's %s:%s" % (conn["host"], conn["port"], want.get("host"), want.get("port")))


def s_gone_false_while_running(c):
    p = c.provider()
    rec = c.rent_running(p)
    c.check(p.gone(rec) is False, "gone() must be False while the box runs")


def s_stop_waits_until_gone(c):
    c.fake.model.gone_after = 3
    p = c.provider()
    rec = c.rent_running(p)
    p.stop(rec)
    c.check(not c.fake.listed(rec["provider_id"]), "stop() returned while the provider still lists the box (it bills on)")


def s_gone_after_stop(c):
    p = c.provider()
    rec = c.rent_running(p)
    p.stop(rec)
    c.check(p.gone(rec) is True, "gone() must be True after stop()")


def s_stop_failure_raises(c):
    p = c.provider()
    rec = c.rent_running(p)
    c.fake.fail("destroy", times=None, status=500)
    c.raises(lambda: p.stop(rec), "stop() while the provider refuses to destroy")
    c.check(c.fake.listed(rec["provider_id"]), "fake sanity: the box should still be listed")
    c.fake.clear_faults()
    p.stop(rec)
    c.check(not c.fake.listed(rec["provider_id"]), "stop() after the provider accepts again left the box listed")


def s_stop_stuck_raises(c):
    p = c.provider()
    rec = c.rent_running(p)
    c.fake.stick(rec["provider_id"])
    c.raises(lambda: p.stop(rec), "stop() of a box that never goes away")


def s_adopt_finds_orphan(c):
    p = c.provider()
    rec = c.rent_running(p)
    pid = rec["provider_id"]
    label = (c.fake.instance(pid) or {}).get("label") or ""
    foreign = None
    if c.env.owner_id in label:
        foreign = c.fake.seed(label.replace(c.env.owner_id, FOREIGN_OWNER))
    unrelated = c.fake.seed("someone-elses-box")
    c.env.forget()
    notes = p.adopt()
    c.check(isinstance(notes, list) and all(isinstance(n, str) for n in notes), "adopt() must return a list of str: %r" % (notes,))
    adopted = [r for r in c.env.records.values() if str(r.get("provider_id")) == str(pid)]
    c.check(adopted, "adopt() did not save a record for orphan %s (label %r) through env.save" % (pid, label))
    c.check(all(r.get("id") for r in adopted), "the adopted record has no id: %r" % adopted)
    c.check(notes, "adopt() saved the orphan but returned no note saying so")
    wrong = [r for r in c.env.records.values() if str(r.get("provider_id")) in (str(foreign), str(unrelated))]
    c.check(not wrong, "adopt() took a box this computer did not rent: %r" % wrong)


def s_adopt_degrades(c):
    p = c.provider()
    c.fake.fail("list", times=None, status=503)
    c.fake.fail("get", times=None, status=503)
    try:
        notes = p.adopt()
    except Exception as e:
        raise KitFailure("adopt() must not raise when the provider's list fails, it raised %s" % type(e).__name__)
    c.check(isinstance(notes, list) and notes and all(isinstance(n, str) for n in notes),
            "adopt() with a failing list must return a note saying so, got %r" % (notes,))


def s_error_echo_scrubbed(c):
    p = c.provider()
    rec = c.rent_running(p)
    errs = []
    c.fake.fail("offers", times=None, status=500, echo_auth=True)
    errs.append(c.raises(lambda: p.offers("any", disk_gb=30, limit=5), "offers() on HTTP 500"))
    c.fake.clear_faults()
    offers = p.offers("any", disk_gb=30, limit=5)
    c.fake.fail("create", times=None, status=500, echo_auth=True)
    errs.append(c.raises(lambda: p.rent(c.new_rec(), offers[0], PUB, dict(OPTS)), "rent() on HTTP 500"))
    c.fake.clear_faults()
    c.fake.fail("destroy", times=None, status=500, echo_auth=True)
    errs.append(c.raises(lambda: p.stop(rec), "stop() on HTTP 500"))
    for e in errs:
        c.check(not contains_key(_exc_text(e), c.key), "%s text contains the key (scrub echoed auth before raising)"
                % type(e).__name__)


def s_key_never_leaks(c, captured=lambda: ""):
    # a full round of its own (so the scenario also means something alone), then search everything seen so far
    p = c.provider()
    p.ready()
    rec = c.rent_running(p)
    p.gone(rec)
    c.fake.fail("get", times=1, status=500, echo_auth=True)
    try:
        p.poll(rec)
    except Exception:
        pass
    p.stop(rec)
    c.env.forget()
    p.adopt()
    hay = [("captured stdout/stderr/logging", captured() or "")]
    hay += [("a return value or exception", h) for h in c.sink]
    hay += [("a saved record", h) for h in c.env.saved]
    where = sorted({what for what, h in hay if contains_key(h or "", c.key)})
    c.check(not where, "the key (or an encoding of it) appears in: %s" % ", ".join(where))
    c.check(not c.fake.key_in_url, "the key was sent in a URL: %r" % c.fake.key_in_url[:3])
    bodies = list(getattr(c.fake, "key_in_body", None) or [])
    bodies += ["%s %s" % (r["method"], r["path"]) for r in c.fake.requests
               if isinstance(r.get("body"), dict) and r["body"].get("_key_in_body")]
    bodies = sorted(set(bodies))
    c.check(not bodies, "the key was sent in a request body (%s): send it in a header only" % ", ".join(bodies[:3]))
    c.check(any(r["authed"] for r in c.fake.requests), "no request carried the key (is the factory wired to env.key_getter?)")


FUNCS = {n: globals()["s_" + n] for n in SCENARIOS}


class _FdCapture:
    """fd 1 and 2 into a temp file (child processes and os.write included); does nothing where fds cannot be swapped"""

    def __init__(self):
        self.text = ""
        self._saved = None

    def __enter__(self):
        try:
            for f in (sys.__stdout__, sys.__stderr__):
                if f:
                    f.flush()
            self._tmp = tempfile.TemporaryFile(mode="a+b")      # O_APPEND: reading mid-run never moves the write point
            self._saved = (os.dup(1), os.dup(2))
            os.dup2(self._tmp.fileno(), 1)
            os.dup2(self._tmp.fileno(), 2)
        except (OSError, ValueError, AttributeError):
            self._restore()
        return self

    def _restore(self):
        if self._saved:
            for f in (sys.__stdout__, sys.__stderr__):
                try:
                    if f:
                        f.flush()
                except (OSError, ValueError):
                    pass
            os.dup2(self._saved[0], 1)
            os.dup2(self._saved[1], 2)
            os.close(self._saved[0])
            os.close(self._saved[1])
            self._saved = None
            try:
                self._tmp.seek(0)
                self.text = self._tmp.read().decode("utf-8", "replace")
            finally:
                self._tmp.close()

    def current(self):
        """what fds 1/2 got so far (also while the capture runs)"""
        if not self._saved:
            return self.text
        for f in (sys.__stdout__, sys.__stderr__):
            try:
                if f:
                    f.flush()
            except (OSError, ValueError):
                pass
        try:
            self._tmp.seek(0)
            return self._tmp.read().decode("utf-8", "replace")
        except (OSError, ValueError):
            return ""

    def __exit__(self, *a):
        self._restore()


@contextlib.contextmanager
def _capture():
    out, err, logs = io.StringIO(), io.StringIO(), io.StringIO()
    h = logging.StreamHandler(logs)
    h.setLevel(logging.DEBUG)
    root = logging.getLogger()
    hooked = [(root, root.level)]
    for lg in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger) and not lg.propagate:
            hooked.append((lg, lg.level))
    for lg, _ in hooked:
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    fd = _FdCapture()
    try:
        with fd, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            yield lambda: out.getvalue() + err.getvalue() + logs.getvalue() + fd.current()
    finally:
        for lg, level in hooked:
            lg.removeHandler(h)
            lg.setLevel(level)


@contextlib.contextmanager
def _loopback_no_proxy():
    """urllib sends even 127.0.0.1 through http_proxy unless no_proxy says otherwise: say so while the kit runs"""
    # Windows: os.environ ignores case, NO_PROXY and no_proxy are one variable (popping one on restore dropped both)
    names = ("NO_PROXY",) if os.name == "nt" else ("NO_PROXY", "no_proxy")
    old = {k: os.environ.get(k) for k in names}
    have = [x.strip() for x in (old["NO_PROXY"] or old.get("no_proxy") or "").split(",") if x.strip()]
    want = ",".join(have + [x for x in ("127.0.0.1", "localhost") if x not in have])
    for k in names:
        os.environ[k] = want
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class _Hung(KitFailure):
    pass


def _run_one(fn, args, timeout):
    box = {}

    def target():
        try:
            fn(*args)
        except BaseException as e:      # noqa: B902 - reported, never swallowed
            box["e"] = e

    t = threading.Thread(target=target, daemon=True, name="gpukit-scenario")
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise _Hung("hung: no answer within %.0fs (stop()/poll() loops must be bounded and sleep through env.sleep, or patch "
                    "the adapter module's time with env.time_shim())" % timeout)
    if "e" in box:
        raise box["e"]


def run_conformance(provider_factory, fake, only=None, skip=None, timeout=30.0, raise_on_fail=True):
    """Run the standard scenarios. provider_factory(env: KitEnv) -> provider; fake: a started FakeRentalServer (or
    anything with the same methods) created with the key the provider must use. Returns a Report; raises AssertionError
    listing every failed scenario when raise_on_fail. The key never appears in the report."""
    key = getattr(fake, "key", None)
    if not key or len(key) < 16:
        raise ValueError("the fake needs a key of 16+ characters (gpukit.conformance.new_key())")
    skip = dict(skip or {})
    names = [n for n in SCENARIOS if not only or n in only]
    unknown = set(only or ()) - set(SCENARIOS)
    if unknown:
        raise ValueError("unknown scenarios: %s" % ", ".join(sorted(unknown)))
    sink = []
    captured = []
    ctx = _Ctx(provider_factory, fake, key, sink)
    with _loopback_no_proxy():
        report = _run_all(provider_factory, fake, key, names, skip, timeout, sink, captured, ctx)
    if raise_on_fail and report.failed:
        raise AssertionError("%d of %d gpukit scenarios failed\n%s" % (len(report.failed), len(report.results), report))
    return report


def _run_all(provider_factory, fake, key, names, skip, timeout, sink, captured, ctx):
    probe = KitEnv(None, fake.base_url)
    try:
        pname = provider_factory(probe).name
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        pname = "?(%s)" % type(e).__name__
    finally:
        probe.unpatch()
    report = Report(redact_key(pname, key))
    hung = []
    for n in names:
        if n in skip:
            report.results.append(Result(n, True, "skipped: %s" % skip[n], skipped=True))
            continue
        fake.reset()
        if hasattr(fake.model, "sold_out"):
            fake.model.sold_out = False
        ctx.fresh()
        t0 = time.time()
        try:
            try:
                with _capture() as got:
                    try:
                        if n == "key_never_leaks":
                            _run_one(FUNCS[n], (ctx, lambda: "".join(captured) + got()), timeout)
                        else:
                            _run_one(FUNCS[n], (ctx,), timeout)
                    finally:
                        captured.append(got())
            except _Hung:
                hung.append(n)      # its thread may still run: keep its patches so it never reaches anything real
                raise
            else:
                ctx.unpatch()
            if n != "key_never_leaks":
                sink.extend(ctx.env.saved)
            report.results.append(Result(n, True, "", time.time() - t0))
        except KeyboardInterrupt:
            ctx.unpatch()
            raise
        except KitFailure as e:
            if n not in hung:
                ctx.unpatch()
            report.results.append(Result(n, False, redact_key(str(e), key), time.time() - t0))
        except BaseException as e:      # SystemExit from an lp die() helper included: a FAIL, never the end of the run
            ctx.unpatch()
            report.results.append(Result(n, False, redact_key("unexpected %s: %s" % (type(e).__name__, e), key)[:400],
                                         time.time() - t0))
    if hung:
        report.notes.append("hung scenario(s) %s: their thread may still run; the fake answers it 410 and its module "
                            "patches were left in place so it cannot reach a real API" % ", ".join(hung))
    return report


def main(argv=None):
    """python3 tests/gpukit/conformance.py: run the kit on the reference provider and print the report"""
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from gpukit import refprovider
    key = new_key()
    with refprovider.kit_adapter(key) as (factory, fake):
        r = run_conformance(factory, fake, raise_on_fail=False)
    print(r)
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main())
