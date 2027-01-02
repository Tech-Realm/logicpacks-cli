"""lp performance gate: the built lp.pyz must stay inside perf/perf-budget.json, or the release is refused.

    python3 perf/gate.py                 # builds nothing: measures dist/lp.pyz (scripts/release.py runs this after the build)
    python3 perf/gate.py --pyz X.pyz     # another build
    python3 perf/gate.py --json          # the measurements as JSON too
    python3 perf/gate.py --baseline OLD.pyz   # timings judged against the released lp, measured in the same run

Timings with --baseline (scripts/release.py passes the released lp.pyz): each run measures the new build and OLD back to back,
so a busy computer slows both. A timing fails when the new median is more than 10% (and at least 3 ms) slower than OLD's, or
over CEILING x its budget (the fastest run), unless the released lp's fastest run is over it too on this machine. A timing that fails
is measured once more with PAIRS_AGAIN fresh pairs, and only that second measurement decides. "Slower" is the median ratio of back-to-back pairs (PAIRS_STARTUP / PAIRS_NETWORK). A command OLD does not have is held to its plain budget x CEILING. Without --baseline: the plain budgets.
Request counts, imports and the budget file are checked the same way in both modes.

Checks, each against perf/perf-budget.json:
  1. startup_ms: median wall time of `python3 lp.pyz <args>` (after a warm-up run) for --version, --help, subcommand --help and
     `agent --tui --first-frame` (the full-screen agent's first frame: stdout is a pipe here, so it draws at 100x30 and exits);
  2. never_imported: modules those commands must not load (python -X importtime), and `import lp.cli` must not load requests
     or any HTTP / TLS / crypto module;
  3. network: commands against a local fake LogicPacks API that answers each request after delay_ms: the number of requests,
     and local overhead = wall time (median of 3) - round_trips x delay_ms;
  4. the budget file itself: a commit that raises any budget must carry a line starting with BUDGET-RAISE in its message.
Exit 0 when everything is inside budget, 1 otherwise.
"""
import glob
import http.server
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUDGET = os.path.join(ROOT, "perf", "perf-budget.json")
NEVER_FOR_CLI = ["requests", "rich", "urllib.request", "http.client", "ssl", "cryptography"]
SLOWER, SLACK_MS, CEILING = 1.10, 3.0, 1.5
PAIRS_STARTUP, PAIRS_NETWORK = 15, 7     # with a baseline: back-to-back pairs; a shared machine swings +-12% between single medians
PAIRS_AGAIN = 25     # a timing that fails against the released lp is measured once more with this many fresh pairs before it fails


def timing_ok(new, old, limit, ratio=None, best=None, old_best=None):
    """(good, note) for one timing (medians in ms). old False = no baseline run (plain budget); None = OLD cannot run this command
    (budget x CEILING). ratio = median of the new/old ratios of back-to-back pairs (noise of the machine hits both halves of a pair);
    best = the fastest new run, held to the ceiling (one busy moment is not a slow lp). old_best = the released lp's fastest run:
    when that is over the ceiling too, this machine is slower than the budgets assume and only the relative rule counts."""
    best = new if best is None else best
    if old is False:
        return new <= limit, ""
    if old is None:
        return best <= limit * CEILING, ", released lp has no such command; ceiling %d" % (limit * CEILING)
    ratio = (new / old if old > 0 else 1.0) if ratio is None else ratio
    slow_box = old_best is not None and old_best > limit * CEILING
    good = (ratio <= SLOWER or new - old <= SLACK_MS) and (slow_box or best <= limit * CEILING)
    return good, ", released lp %.0f ms (%+.0f%% by pairs), ceiling %d%s" % (
        old, 100.0 * (ratio - 1), limit * CEILING, " (not counted: the released lp is over it on this machine)" if slow_box else "")


def again_if_failed(measure, first, has_old):
    """measure(n pairs) -> (..., good, note). A timing that fails against the released lp is measured once more with PAIRS_AGAIN
    fresh pairs, and that second measurement decides (one noisy stretch on a shared machine is not a slower lp)."""
    r = measure(first)
    if has_old and not r[-2]:
        r = measure(PAIRS_AGAIN)
        r = r[:-1] + (r[-1] + ", measured again with %d pairs" % PAIRS_AGAIN,)
    return r


# ------------------------------------------------------------------ budget raises need BUDGET-RAISE
def _leaves(d, path=()):
    """Numeric budgets and import lists by path (keys starting with _ are notes)."""
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            if not str(k).startswith("_"):
                out.update(_leaves(v, path + (k,)))
    elif isinstance(d, list):
        out[path] = set(d)
    elif isinstance(d, (int, float)) and not isinstance(d, bool):
        out[path] = d
    return out


LOOSER_WHEN_LOWER = {("runs",), ("network", "delay_ms")}   # fewer runs / a smaller fake delay make the gate easier too


def raised(old, new):
    """Paths where `new` is looser than `old`."""
    a, b = _leaves(old or {}), _leaves(new or {})
    out = []
    for p, v in a.items():
        w = b.get(p)
        if w is None:
            out.append("/".join(p) + " removed")
        elif isinstance(v, set):
            if v - w:
                out.append("/".join(p) + " no longer forbids " + ", ".join(sorted(v - w)))
        elif p in LOOSER_WHEN_LOWER:
            if w < v:
                out.append("%s %s -> %s" % ("/".join(p), v, w))
        elif w > v:
            out.append("%s %s -> %s" % ("/".join(p), v, w))
    return out


def _git(*a):
    return subprocess.run(["git", "-C", ROOT] + list(a), capture_output=True, text=True)


def check_raises():
    """Every commit that loosened perf/perf-budget.json must say BUDGET-RAISE; an uncommitted loosening fails too."""
    bad = []
    rel = "perf/perf-budget.json"
    for c in _git("log", "--format=%H", "--", rel).stdout.split():
        new = _git("show", "%s:%s" % (c, rel))
        old = _git("show", "%s^:%s" % (c, rel))
        if new.returncode or old.returncode:
            continue   # the commit that made the file
        r = raised(json.loads(old.stdout), json.loads(new.stdout))
        msg = _git("log", "-1", "--format=%B", c).stdout
        if r and not re.search(r"(?m)^BUDGET-RAISE", msg):
            bad.append("commit %s raises budgets without a BUDGET-RAISE line: %s" % (c[:10], "; ".join(r)))
    head = _git("show", "HEAD:" + rel)
    if head.returncode == 0:
        r = raised(json.loads(head.stdout), json.load(open(BUDGET)))
        if r:
            bad.append("uncommitted budget raise (commit it with a BUDGET-RAISE line): %s" % "; ".join(r))
    return bad


# ------------------------------------------------------------------ fake LogicPacks API
class Fake:
    def __init__(self, delay_ms):
        self.delay = delay_ms / 1000.0
        self.count = 0
        lock = threading.Lock()
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _answer(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                with lock:
                    fake.count += 1
                time.sleep(fake.delay)
                p = self.path.split("?")[0]
                if p == "/v1/me":
                    d = {"handle": "gate", "tier": "free", "credits": 5, "apps": []}
                elif p == "/api.json":
                    d = {"machines": {"node": {"now": {"up": True}, "uptime_7d": 99.9}}}
                elif p == "/v1/apps":
                    d = {"apps": [{"app": "gate", "size": "small", "deployments": []}], "used": 1, "max": 3}
                elif p.startswith("/v1/apps/"):
                    d = {"ok": True} if self.command == "DELETE" else {"name": "gate", "deployments": []}
                elif p.startswith("/v1/machines"):
                    d = {"machines": [], "credits": {"balance": 1, "burn_per_hour_now": 0, "storage_gb": 0, "tier": "free"}}
                elif p.startswith("/v1/gpu/launch"):
                    d = {"launches": []}
                else:
                    d = {"error": "not here"}
                b = json.dumps(d).encode()
                self.send_response(200 if "error" not in d else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            do_GET = do_POST = do_DELETE = do_PUT = _answer

        class Srv(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def server_bind(self):          # no socket.getfqdn() reverse lookup: ~30 s on macOS CI runners
                import socketserver
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

        self.srv = Srv(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]


# ------------------------------------------------------------------ measuring
def _run(py, pyz, args, env, cwd):
    t = time.perf_counter()
    p = subprocess.run([py, pyz] + args, env=env, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    return (time.perf_counter() - t) * 1000, p


def _imports(py, pyz, args, env, cwd, code=None):
    cmd = [py, "-X", "importtime"] + (["-c", code] if code else [pyz] + args)
    e = dict(env, PYTHONPATH=pyz) if code else env
    p = subprocess.run(cmd, env=e, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    return {ln.split("|")[-1].strip() for ln in p.stderr.splitlines() if ln.startswith("import time:")}


def main():
    pyz = os.path.join(ROOT, "dist", "lp.pyz")
    if "--pyz" in sys.argv:
        pyz = os.path.abspath(sys.argv[sys.argv.index("--pyz") + 1])
    base = os.path.abspath(sys.argv[sys.argv.index("--baseline") + 1]) if "--baseline" in sys.argv else None
    py = os.environ.get("LP_GATE_PYTHON") or sys.executable
    budget = json.load(open(BUDGET))
    runs = int(budget.get("runs", 7))
    work = tempfile.mkdtemp(prefix="lp-perf-")
    home = os.path.join(work, "home")
    cwd = os.path.join(work, "gate")   # app name for deploy commands = the folder name
    os.makedirs(home)
    os.makedirs(cwd)
    fails, report = [], {"pyz": pyz, "baseline": base, "python": py, "startup_ms": {}, "network": {}, "never_imported": {}}
    env = {"HOME": home, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "en_US.UTF-8", "LP_MASTER_BACKEND": "file",
           "COLUMNS": "100"}

    def ok(name, good, detail):
        print("%s  %-46s %s" % ("PASS" if good else "FAIL", name, detail), flush=True)
        if not good:
            fails.append("%s: %s" % (name, detail))

    try:
        _run(py, pyz, ["--version"], env, cwd)   # warm-up: unpacks the zipapp once, writes bytecode
        if base:
            _run(py, base, ["--version"], env, cwd)
        for args, limit in budget["startup_ms"].items():
            if args.startswith("_"):
                continue
            a = args.split()
            _run(py, pyz, a, env, cwd)
            old = False
            if base:
                _, pb = _run(py, base, a, env, cwd)
                old = None if pb.returncode else True

            def startup(n, has_old):
                ts, tb, p = [], [], None
                for i in range(n):
                    if has_old and i % 2:           # the order alternates: neither build always runs second
                        tb.append(_run(py, base, a, env, cwd)[0])
                    ms, p = _run(py, pyz, a, env, cwd)
                    ts.append(ms)
                    if has_old and not i % 2:
                        tb.append(_run(py, base, a, env, cwd)[0])
                med, o, ratio, ob = statistics.median(ts), old, None, None
                if has_old:
                    o, ratio, ob = statistics.median(tb), statistics.median(x / y for x, y in zip(ts, tb) if y > 0), min(tb)
                return (med, p) + timing_ok(med, o, limit, ratio, min(ts), ob)
            med, p, good, note = again_if_failed(lambda n: startup(n, old), max(runs, PAIRS_STARTUP) if old else runs, old)
            report["startup_ms"][args] = round(med, 1)
            ok("startup: lp " + args, good and p.returncode == 0 and "Traceback" not in p.stderr,
               "%.0f ms (budget %d%s)%s" % (med, limit, note, "" if p.returncode == 0 else " exit %d: %s" % (p.returncode, p.stderr[-200:])))

        mods = _imports(py, pyz, [], env, cwd, code="import lp.cli")
        bad = sorted(m for m in NEVER_FOR_CLI if m in mods or any(x.startswith(m + ".") for x in mods))
        report["never_imported"]["import lp.cli"] = bad
        ok("imports: import lp.cli", not bad, "loads %s" % ", ".join(bad) if bad else "no HTTP/TLS/crypto/requests")
        bare = _imports(py, pyz, [], env, cwd, code="import runpy, importlib.util")    # what this Python loads to run a zipapp at all
        # (a sitecustomize may load re; on 3.9 runpy's importlib.abc imports typing, so re)
        for args, never in budget.get("never_imported", {}).items():
            if args.startswith("_"):
                continue
            mods = _imports(py, pyz, args.split(), env, cwd)
            bad = sorted(m for m in never if m in mods and m not in bare)
            report["never_imported"][args] = bad
            ok("imports: lp " + args, not bad, "loads %s" % ", ".join(bad) if bad else "%d modules, none forbidden" % len(mods))

        net = budget["network"]
        fake = Fake(net["delay_ms"])
        nenv = dict(env, LPD_API=fake.url, LPM_API=fake.url, LP_STATUS_URL=fake.url + "/api.json", LPD_TOKEN="lpd_gate_token")
        def measure(z, a, cached):
            if not cached:   # every run starts with no cached sign-in or status page
                for f in glob.glob(os.path.join(home, ".logicpacks", "cache", "*.json")):
                    os.remove(f)
            before = fake.count
            ms, p = _run(py, z, a, nenv, cwd)
            return ms, fake.count - before, p

        for name, lim in net["commands"].items():
            a, cached = name.replace("(cached)", "").split(), "(cached)" in name
            old = False
            if base:   # the released lp: same warm state, and (cached) gets its own cache from its own first run
                if not cached:
                    subprocess.run([py, base, "--version"], env=nenv, cwd=cwd, capture_output=True)
                old = None if measure(base, a, cached)[2].returncode else True
            if not cached:
                subprocess.run([py, pyz, "--version"], env=nenv, cwd=cwd, capture_output=True)   # same warm state for each
            else:
                measure(pyz, a, False)   # the new build fills the cache it is then measured with
            rt = lim["round_trips"] * net["delay_ms"]

            def network(count, has_old):
                samples, olds = [], []   # median of 3 (one busy moment on this computer is not a slow lp); requests: the most of any run
                for i in range(count):
                    if has_old and i % 2:           # the order alternates: neither build always runs second
                        olds.append(measure(base, a, cached)[0])
                        if cached:
                            measure(pyz, a, False)   # back to the new build's own cache
                    ms, n, p = measure(pyz, a, cached)
                    samples.append((ms, n, p))
                    if has_old and not i % 2:
                        olds.append(measure(base, a, cached)[0])
                        if cached:
                            measure(pyz, a, False)
                    if p.returncode:
                        break
                ms, n = statistics.median(x[0] for x in samples), max(x[1] for x in samples)
                local, o, ratio, ob = ms - rt, old, None, None
                if has_old:
                    o = statistics.median(olds) - rt
                    ratio = statistics.median(max(1.0, x[0] - rt) / max(1.0, y - rt) for x, y in zip(samples, olds))
                    ob = min(olds) - rt
                return (ms, n, p, local) + timing_ok(local, o, lim["local_ms"], ratio, min(x[0] for x in samples) - rt, ob)
            ms, n, p, local, tgood, note = again_if_failed(lambda c: network(c, old), PAIRS_NETWORK if old else 3, old)
            report["network"][name] = {"wall_ms": round(ms, 1), "requests": n, "local_ms": round(local, 1)}
            good = p.returncode == 0 and n <= lim["requests"] and tgood
            ok("network: lp " + name, good, "%d request(s) (budget %d), %.0f ms wall, %.0f ms local (budget %d%s)%s" % (
                n, lim["requests"], ms, local, lim["local_ms"], note, "" if p.returncode == 0 else " exit %d: %s" % (p.returncode, (p.stdout + p.stderr)[-200:])))
        fake.srv.shutdown()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    for b in check_raises():
        ok("budget file", False, b)
    if not any(f.startswith("budget file") for f in fails):
        ok("budget file", True, "no budget raised without BUDGET-RAISE")
    if "--json" in sys.argv:
        print(json.dumps(report, indent=1))
    print("\nPERF GATE %s (%d problem(s))" % ("PASSED" if not fails else "FAILED", len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
