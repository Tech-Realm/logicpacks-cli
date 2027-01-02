"""Network checks that never stall a command: name resolution and TCP connects run in daemon threads, in parallel, under one
total time budget (`lpc doctor` uses it; offline, a plain getaddrinfo can hang 5-10 s before it fails).

  start_resolve(host) / start_tcp(host, port, timeout)   start a check now (or reuse this run's), return its Job
  Job.wait(deadline)        (done, ok, detail, ms); done is False when the deadline passed first (the thread keeps going,
                            it is a daemon thread, so it never holds the process up at exit)
  dns(hosts, budget)        {"state": "ok"|"slow"|"offline", "hosts": {host: {...}}, "ms": N}
                            ok: some name resolved; offline: every lookup failed (no network / no DNS server);
                            slow: no lookup answered within the budget
  call(fn, deadline)        run fn() in a daemon thread and wait until the deadline: (done, value)
  reset()                   forget this run's results (tests)

Results are cached per run (per process), keyed by check, so two callers asking the same thing share one lookup.
socket.getaddrinfo / socket.create_connection are looked up at call time, so tests can patch them. Light: stdlib only.
"""
import socket
import threading
import time

BUDGET = 1.5            # seconds for all network checks of one command (lpc doctor --timeout overrides it)
MAX_BUDGET = 60.0

_lock = threading.Lock()
_jobs = {}


class Job:
    def __init__(self, key, fn):
        self.key = key
        self.started = time.monotonic()
        self.ms = None
        self.ok = False
        self.detail = ""
        self.value = None
        self._done = threading.Event()
        self._fn = fn
        t = threading.Thread(target=self._run, name="lpc-net-%s" % key[0], daemon=True)
        t.start()

    def _run(self):
        try:
            self.ok, self.detail, self.value = self._fn()
        except Exception as e:       # a check never raises into the caller
            self.ok, self.detail = False, _err(e)
        self.ms = int((time.monotonic() - self.started) * 1000)
        self._done.set()

    def done(self):
        return self._done.is_set()

    def wait(self, deadline):
        self._done.wait(max(0.0, deadline - time.monotonic()))
        if not self._done.is_set():
            return False, False, "no answer in %.1f s" % (time.monotonic() - self.started), None
        return True, self.ok, self.detail, self.ms


def _err(e):
    if isinstance(e, socket.gaierror):
        return "cannot resolve (%s)" % (e.strerror or e.args[-1] if e.args else e)
    if isinstance(e, socket.timeout):
        return "timed out"
    s = getattr(e, "strerror", None) or str(e) or e.__class__.__name__
    return s[:120]


def _job(key, fn):
    with _lock:
        j = _jobs.get(key)
        if j is None:
            j = _jobs[key] = Job(key, fn)
        return j


def start_resolve(host, port=443):
    def fn():
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        addrs = sorted({i[4][0] for i in infos})
        return bool(addrs), ("%d address%s" % (len(addrs), "" if len(addrs) == 1 else "es")) if addrs else "no address", addrs
    return _job(("dns", host, port), fn)


def start_tcp(host, port, timeout=1.0):
    def fn():
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, "connects", None
    return _job(("tcp", host, int(port)), fn)


def call(fn, deadline, name="call"):
    """fn() in a daemon thread; (True, value) when it returned before the deadline, else (False, None). Not cached."""
    box = {}
    ev = threading.Event()

    def run():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e
        ev.set()
    threading.Thread(target=run, name="lpc-net-" + name, daemon=True).start()
    ev.wait(max(0.0, deadline - time.monotonic()))
    if not ev.is_set():
        return False, None
    if "e" in box:
        raise box["e"]
    return True, box.get("v")


def dns(hosts, budget=BUDGET, deadline=None):
    """Resolve every host in parallel; wait at most `budget` seconds in all (or until `deadline`, a time.monotonic())."""
    t0 = time.monotonic()
    deadline = deadline if deadline is not None else t0 + budget
    jobs = [(h, start_resolve(h)) for h in hosts]
    res, done_all, any_ok = {}, True, False
    for h, j in jobs:
        done, ok, detail, ms = j.wait(deadline)
        res[h] = {"done": done, "ok": ok, "detail": detail, "ms": ms}
        done_all = done_all and done
        any_ok = any_ok or ok
    state = "ok" if any_ok else ("offline" if done_all else "slow")
    return {"state": state, "hosts": res, "ms": int((time.monotonic() - t0) * 1000)}


def parse_budget(v):
    """A --timeout value in seconds: a number > 0 and <= 60; ValueError otherwise."""
    b = float(v)
    if not (0 < b <= MAX_BUDGET) or b != b:
        raise ValueError(v)
    return b


def reset():
    with _lock:
        _jobs.clear()
