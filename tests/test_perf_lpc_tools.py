"""perf/lpc/measure.py: the numbers (percentiles, budget comparison, import profiles), the plan, and real runs:
--dry-run, one iteration against a fake lpc (tests/fixtures/perf_lpc/fake_lpc.py), one iteration against this checkout's
real `python -m lp.lpc.main` with the fake lpws, the error path and --strict."""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import shutil
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEASURE = os.path.join(ROOT, "perf", "lpc", "measure.py")
FAKE_LPC = os.path.join(ROOT, "tests", "fixtures", "perf_lpc", "fake_lpc.py")
IS_WIN = sys.platform.startswith("win")

_spec = importlib.util.spec_from_file_location("lpc_measure", MEASURE)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

QUICK = ["-n", "1", "--cold", "1", "--reuse-per-cold", "1", "--warmup", "0", "--importtime-runs", "1", "-q"]


def _env(**kw):
    env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k not in ("FAKE_LPC_FAIL",)}
    env.update(kw)
    return env


def _measure(args, env=None, timeout=180):
    r = subprocess.run([sys.executable, MEASURE] + args, cwd=ROOT, env=env or _env(), capture_output=True, timeout=timeout)
    return r, r.stdout.decode()


def _port_open(port):
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


BUDGET = {"status": "target", "metrics": {
    "cold_ready_ms": {"stat": "p50", "ms": {"darwin": 300}},
    "reuse_ready_ms": {"stat": "p95", "ms": {"darwin": 100, "linux": 120}},
    "help_ms": {"ms": {"any": 150}},
    "version_ms": {"ms": {"any": 150, "windows": 400}},
}}


class TestNumbers(unittest.TestCase):
    def test_percentile(self):
        self.assertIsNone(M.percentile([], 50))
        self.assertEqual(M.percentile([7], 95), 7.0)
        self.assertEqual(M.percentile([3, 1, 2], 50), 2.0)
        self.assertEqual(M.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertAlmostEqual(M.percentile(list(range(1, 101)), 95), 95.05)
        self.assertEqual(M.percentile([10, 20], 100), 20.0)

    def test_summarize(self):
        s = M.summarize([30, 10, 20, None])
        self.assertEqual((s["n"], s["p50"], s["min"], s["max"], s["mean"]), (3, 20.0, 10.0, 30.0, 20.0))
        self.assertEqual(s["p95"], 29.0)
        self.assertEqual(M.summarize([]), {"n": 0})

    def test_machine_is_os_and_arch_only(self):
        m = M.machine()
        self.assertEqual(set(m), {"os", "os_release", "arch", "python"})
        self.assertIn(m["os"], ("darwin", "linux", "windows"))
        blob = json.dumps(m).lower()
        for bad in ("macbook", "intel", "apple m", "ryzen", "xeon", "thinkpad", socket.gethostname().lower()):
            self.assertNotIn(bad, blob)


class TestBudget(unittest.TestCase):
    def test_shipped_budget_is_valid_targets(self):
        b = M.load_budget()
        self.assertEqual(b["status"], "target")
        ms = {k: v["ms"] for k, v in b["metrics"].items()}
        self.assertEqual(ms["cold_ready_ms"]["darwin"], 300)
        self.assertEqual(ms["reuse_ready_ms"]["darwin"], 100)
        self.assertEqual(ms["help_ms"]["any"], 150)
        for v in b["metrics"].values():
            self.assertEqual(v.get("kind"), "target")

    def test_target_for_os_then_any(self):
        self.assertEqual(M.target_for(BUDGET["metrics"]["version_ms"], "windows"), 400)
        self.assertEqual(M.target_for(BUDGET["metrics"]["version_ms"], "darwin"), 150)
        self.assertIsNone(M.target_for(BUDGET["metrics"]["cold_ready_ms"], "linux"))

    def test_compare_statuses(self):
        metrics = {"cold_ready_ms": {"p50": 299.9, "p95": 900}, "reuse_ready_ms": {"p50": 50, "p95": 101},
                   "help_ms": {"p50": 150, "p95": 160}}
        rows = {r["metric"]: r for r in M.compare(metrics, BUDGET, "darwin")}
        self.assertEqual(rows["cold_ready_ms"]["status"], "within")            # p50 compared, the p95 900 does not matter
        self.assertEqual(rows["reuse_ready_ms"]["status"], "over")             # this one compares p95
        self.assertEqual(rows["reuse_ready_ms"]["value"], 101)
        self.assertEqual(rows["help_ms"]["status"], "over")                    # strictly under the target
        self.assertEqual(rows["help_ms"]["ratio"], 1.0)
        self.assertEqual(rows["version_ms"]["status"], "missing")
        self.assertEqual([r["metric"] for r in M.over_targets(rows.values())], ["help_ms", "reuse_ready_ms"])
        lin = {r["metric"]: r for r in M.compare(metrics, BUDGET, "linux")}
        self.assertEqual(lin["cold_ready_ms"]["status"], "no_budget")
        self.assertEqual(lin["reuse_ready_ms"]["target_ms"], 120)
        self.assertEqual(lin["reuse_ready_ms"]["status"], "within")

    def test_bad_budgets_refused(self):
        for bad in ({}, {"metrics": []}, {"metrics": {"x": {"ms": {}}}}, {"metrics": {"x": {"ms": {"any": -1}}}},
                    {"metrics": {"x": {"ms": {"any": True}}}}, {"metrics": {"x": {"stat": "p99", "ms": {"any": 1}}}}):
            with self.assertRaises(ValueError, msg=bad):
                M.check_budget(bad)


IT = """import time: self [us] | cumulative | imported package
import time:       100 |        100 |   _io
import time:      2000 |       2500 | encodings
import time:       300 |        300 |     lp.lpc.out
import time:      5000 |       9000 | lp.lpc.main
import time:       999 |        999 | encodings
"""


class TestImports(unittest.TestCase):
    def test_parse_importtime(self):
        m = M.parse_importtime(IT)
        self.assertEqual(m["encodings"], (2000, 2500))              # first occurrence wins
        self.assertEqual(m["lp.lpc.out"], (300, 300))
        self.assertEqual(len(m), 4)

    def test_import_report_median_and_top(self):
        a = M.parse_importtime(IT)
        b = dict(a, **{"lp.lpc.main": (7000, 11000)})
        c = dict(a, **{"lp.lpc.main": (6000, 10000)})
        r = M.import_report([a, b, c], top=2)
        self.assertEqual(r["runs"], 3)
        self.assertEqual([x["module"] for x in r["top_self"]], ["lp.lpc.main", "encodings"])
        self.assertEqual(r["top_self"][0], {"module": "lp.lpc.main", "self_ms": 6.0, "cumulative_ms": 10.0})
        self.assertEqual([x["module"] for x in r["top_cumulative"]], ["lp.lpc.main", "encodings"])
        self.assertEqual(r["lp_self_ms"], 6.3)
        self.assertEqual(r["total_self_ms"], 8.4)


class TestPlanBits(unittest.TestCase):
    def test_url_from_line_and_redact(self):
        u, d = M.url_from_line('{"ok": true, "url": "http://127.0.0.1:5/pair#token=abc", "ms": 3}')
        self.assertEqual((u, d["ms"]), ("http://127.0.0.1:5/pair#token=abc", 3))
        u, d = M.url_from_line("code proj: http://127.0.0.1:8/pair?x=1 more")
        self.assertEqual((u, d), ("http://127.0.0.1:8/pair?x=1", {}))
        self.assertEqual(M.url_from_line("nothing"), (None, {}))
        self.assertEqual(M.redact("http://127.0.0.1:5/pair#token=abc"), "http://127.0.0.1:5/pair")
        self.assertEqual(M.redact("http://h:1/p?token=x#y"), "http://h:1/p")
        self.assertEqual(M._port_of("http://127.0.0.1:4321/pair"), 4321)
        self.assertNotIn("abc", M._tail(b"see http://x/pair#token=abc"))

    def test_resolve_lpc(self):
        argv, root, label = M.resolve_lpc(None, "py")
        self.assertEqual((argv, root), (["py", "-m", "lp.lpc.main"], M.ROOT))
        argv, root, _ = M.resolve_lpc(ROOT, "py")
        self.assertEqual(root, ROOT)
        argv, root, label = M.resolve_lpc(FAKE_LPC + " --flag", "py")
        self.assertEqual((argv, root), (["py", FAKE_LPC, "--flag"], None))
        self.assertTrue(label.startswith("command:"))
        with self.assertRaises(M.StepError):
            M.resolve_lpc(tempfile.gettempdir(), "py")            # a folder that is no lpc checkout

    def test_importtime_argv(self):
        self.assertEqual(M.importtime_argv(["/usr/bin/python3", "-m", "x"]), ["/usr/bin/python3", "-X", "importtime", "-m", "x"])
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        script = os.path.join(d, "lpc")
        with open(script, "w") as f:
            f.write("#!/opt/py/bin/python3.12\nprint(1)\n")
        self.assertEqual(M.importtime_argv([script, "code"]), ["/opt/py/bin/python3.12", "-X", "importtime", script, "code"])
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho\n")
        self.assertIsNone(M.importtime_argv([script]))


def _fake_site(pages, always_gzip=False, vary=True):
    """A fetch() for M.page_weight over PAGES {path: (body bytes, content type)}: gzip when asked (or always)."""
    import gzip
    calls = []

    def fetch(host, port, path, ae):
        calls.append((path, ae))
        if path not in pages:
            return 404, b"no", {}
        body, ctype = pages[path]
        h = {"content-type": ctype}
        if vary:
            h["vary"] = "Accept-Encoding"
        if always_gzip or (ae and "gzip" in ae):
            body = gzip.compress(body)
            h["content-encoding"] = "gzip"
        return 200, body, h
    fetch.calls = calls
    return fetch


class TestPageWeight(unittest.TestCase):
    PAGES = {
        "/": (b'<html><head><link rel="stylesheet" href="/s/app.css"><script src="/s/app.js"></script>'
              b'<script src="https://cdn.example.com/x.js"></script><img src="data:image/png;base64,AA">'
              b'<a href="#top">top</a></head><body>' + b"x" * 2000 + b"</body></html>", "text/html"),
        "/s/app.js": (b"let a = 1;\n" * 300, "text/javascript"),
        "/s/app.css": (b"@font-face{font-family:F;src:url(/f/a.woff2) format('woff2')} body{color:red}" + b" " * 500, "text/css"),
        "/f/a.woff2": (b"\x00" * 900, "font/woff2"),
    }

    def test_counts_first_load_and_fonts(self):
        f = _fake_site(self.PAGES)
        w = M.page_weight("http://127.0.0.1:1234/pair#token=secret", fetch=f)
        self.assertEqual(sorted(x["path"] for x in w["files"]), ["/", "/f/a.woff2", "/s/app.css", "/s/app.js"])
        self.assertEqual(w["fonts"], ["/f/a.woff2"])
        self.assertEqual(w["font_count"], 1)
        self.assertEqual(w["plain_bytes"], sum(len(b) for b, _t in self.PAGES.values()))
        self.assertLess(w["wire_gzip_bytes"], w["wire_no_accept_bytes"])
        self.assertEqual(w["wire_no_accept_bytes"], w["plain_bytes"])
        self.assertEqual(w["gzip_without_asking"], [])
        self.assertEqual(w["missing_vary"], [])
        self.assertEqual(w["errors"], [])
        self.assertFalse(any("cdn.example.com" in p or "token" in p or p.startswith("data:") for p, _ae in f.calls))
        self.assertEqual({ae for _p, ae in f.calls}, {"gzip", None})

    def test_gzip_sent_unasked_and_no_vary_are_reported(self):
        pages = {"/": (b'<script src="/h/hub.js"></script>' + b"y" * 800, "text/html"), "/h/hub.js": (b"z" * 900, "text/javascript")}
        w = M.page_weight("http://127.0.0.1:7470/pair", fetch=_fake_site(pages, always_gzip=True, vary=False))
        self.assertEqual(w["gzip_without_asking"], ["/", "/h/hub.js"])
        self.assertEqual(w["missing_vary"], ["/", "/h/hub.js"])
        self.assertEqual(w["wire_gzip_bytes"], w["wire_no_accept_bytes"])
        self.assertEqual(w["font_count"], 0)

    def test_missing_asset_is_an_error_not_a_crash(self):
        pages = {"/": (b'<script src="/gone.js"></script>', "text/html")}
        w = M.page_weight("http://127.0.0.1:1/", fetch=_fake_site(pages))
        self.assertEqual([x["path"] for x in w["files"]], ["/"])
        self.assertEqual(len(w["errors"]), 1)
        self.assertIn("/gone.js", w["errors"][0])

    def test_same_origin(self):
        self.assertEqual(M._same_origin("/s/a.js?v=1", "/"), "/s/a.js?v=1")
        self.assertEqual(M._same_origin("b.js", "/s/app.css"), "/s/b.js")
        for ref in ("https://x.example/a.js", "//x.example/a.js", "data:font/woff2;base64,AA", "javascript:void(0)", "mailto:a@b"):
            self.assertIsNone(M._same_origin(ref, "/"), ref)


def _gone(pid, limit=5.0):
    """True once pid is gone. A SIGKILLed server whose parent already exited is reaped by init a moment later, so allow
    a short wait (a busy machine showed the pid for a few ms after the kill)."""
    import time
    t0 = time.time()
    while M.pid_alive(pid) and time.time() - t0 < limit:
        time.sleep(0.02)
    return not M.pid_alive(pid)


class TestRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="perf-lpc-t-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_dry_run_runs_nothing_and_is_json(self):
        out = os.path.join(self.tmp, "plan.json")
        r, text = _measure(["--dry-run", "--out", out])
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(text)
        self.assertEqual(d, json.load(open(out)))
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["schema"], 1)
        names = [s["name"] for s in d["plan"]["steps"]]
        for n in ("version_ms", "help_ms", "importtime", "cold_ready_ms", "reuse_ready_ms", "stop_ms"):
            self.assertIn(n, names)
        self.assertEqual({r["status"] for r in d["budget"]} - {"missing", "no_budget"}, set())
        self.assertNotIn("metrics", d)

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_one_iteration_against_fake_lpc(self):
        out = os.path.join(self.tmp, "r.json")
        r, text = _measure(QUICK + ["--out", out, "--keep-home"], env=_env(LPC_UNDER_TEST=FAKE_LPC))
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(text)
        self.assertEqual(d, json.load(open(out)))
        self.assertFalse(d["dry_run"])
        self.assertTrue(d["lpc"].startswith("command:"), d["lpc"])
        self.assertEqual(d["errors"], [])
        for k in ("version_ms", "help_ms", "python_floor_ms", "cold_ready_ms", "cold_exit_ms", "cold_inproc_ms",
                  "reuse_ready_ms", "stop_ms"):
            self.assertEqual(d["metrics"][k]["n"], 1, k)
            self.assertGreater(d["metrics"][k]["p50"], 0, k)
            self.assertEqual(d["metrics"][k]["p50"], d["metrics"][k]["p95"], k)
        self.assertNotIn("import_ms", d["metrics"])                # not the lp package: no `import lp.lpc.main`
        self.assertGreater(d["imports"]["modules"], 5)
        self.assertLessEqual(len(d["imports"]["top_self"]), 20)
        self.assertIsNotNone(d["imports_code_reuse"])
        self.assertEqual({r["metric"] for r in d["budget"]}, {"cold_ready_ms", "reuse_ready_ms", "help_ms", "version_ms",
                                                          "hub_cold_ready_ms", "hub_reuse_ready_ms"})
        self.assertEqual(d["over"], [r["metric"] for r in d["budget"] if r["status"] == "over"])
        self.assertNotIn("token=", text)
        self.assertNotIn("secret", text)
        # nothing left running: the fake's state folder is empty after the run
        fake_state = os.path.join(d["home"], "lp-home", "fake")
        self.assertEqual(os.listdir(fake_state), [])
        shutil.rmtree(d["home"], True)

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_first_run_hub_and_page_weight_against_fake_lpc(self):
        r, text = _measure(QUICK + ["--first-run", "2", "--hub", "1", "--page-weight", "--keep-home"],
                           env=_env(LPC_UNDER_TEST=FAKE_LPC))
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        self.assertEqual(d["errors"], [])
        m = d["metrics"]
        self.assertEqual(m["first_ready_ms"]["n"], 2)
        self.assertEqual(m["first_exit_ms"]["n"], 2)
        for k in ("hub_cold_ready_ms", "hub_reuse_ready_ms", "hub_stop_ms"):
            self.assertEqual(m[k]["n"], 1, k)
            self.assertGreater(m[k]["p50"], 0, k)
        for kind in ("code", "hub"):
            w = d["page_weight"][kind]
            self.assertEqual([f["path"] for f in w["files"]], ["/", "/a.js"], kind)
            self.assertEqual(w["gzip_without_asking"], [], kind)
            self.assertEqual(w["missing_vary"], [], kind)
            self.assertEqual(w["font_count"], 0, kind)
            self.assertLess(w["wire_gzip_bytes"], w["wire_no_accept_bytes"], kind)
        self.assertNotIn("token=", text)
        self.assertNotIn("secret", text)
        self.assertIn("hub_cold_ready_ms", {r["metric"] for r in d["budget"]})
        # nothing left running, no copies left behind
        for st in (os.path.join(d["home"], "lp-home", "fake"), os.path.join(d["home"], "hub-home", ".logicpacks", "fake")):
            self.assertEqual(os.listdir(st), [], st)
        self.assertFalse([f for f in os.listdir(d["home"]) if f.startswith(("pyc-first-", "bin-first-"))])

    def test_dry_run_names_the_new_steps_and_why_they_skip(self):
        r, text = _measure(["--dry-run"])
        self.assertEqual(r.returncode, 0, r.stderr)
        steps = {s["name"]: s for s in json.loads(text)["plan"]["steps"]}
        self.assertEqual(steps["first_ready_ms"]["skip"], "--first-run 0")
        self.assertEqual(steps["hub_cold_ready_ms"]["skip"], "--hub 0")
        self.assertEqual(steps["page_weight"]["skip"], "no --page-weight")
        r, text = _measure(["--dry-run", "--first-run", "3", "--hub", "2", "--page-weight", "--reuse-per-cold", "2"])
        steps = {s["name"]: s for s in json.loads(text)["plan"]["steps"]}
        # asked for: they run, except on Windows without a real lpws build (the fake lpws is a sh script there)
        srv = "the fake lpws needs sh: give a real build with --bin-dir on Windows" if IS_WIN else None
        self.assertEqual(steps["cold_ready_ms"]["skip"], srv)
        self.assertEqual((steps["first_ready_ms"]["runs"], steps["first_ready_ms"]["skip"]), (3, srv))
        self.assertEqual((steps["hub_reuse_ready_ms"]["runs"], steps["hub_reuse_ready_ms"]["skip"]), (4, srv))
        self.assertEqual(steps["page_weight"]["skip"], srv)
        r, _t = _measure(["--dry-run", "--hub", "-1"])
        self.assertEqual(r.returncode, 2)

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpws is a POSIX shell script")
    def test_first_run_with_real_lpc_copies_the_binaries(self):
        r, text = _measure(QUICK + ["--first-run", "1", "--keep-home"], env=_env(LPC_UNDER_TEST=ROOT))
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        self.assertEqual(d["errors"], [])
        self.assertEqual(d["metrics"]["first_ready_ms"]["n"], 1)
        self.assertFalse([f for f in os.listdir(d["home"]) if f.startswith(("pyc-first-", "bin-first-"))])

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpws is a POSIX shell script")
    def test_one_iteration_against_real_lpc_with_fake_lpws(self):
        r, text = _measure(QUICK + ["--keep-home"], env=_env(LPC_UNDER_TEST=ROOT))
        self.assertEqual(r.returncode, 0, r.stderr.decode()[-2000:])
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        self.assertEqual(d["errors"], [])
        self.assertEqual(d["lpws"], "fake")
        self.assertEqual(d["metrics"]["import_ms"]["n"], 1)
        self.assertEqual(d["metrics"]["cold_ready_ms"]["n"], 1)
        self.assertEqual(d["metrics"]["reuse_ready_ms"]["n"], 1)
        self.assertGreaterEqual(d["metrics"]["cold_exit_ms"]["p50"], d["metrics"]["cold_inproc_ms"]["p50"])
        self.assertTrue(any(m["module"].startswith("lp.lpc") for m in d["imports_code_reuse"]["top_cumulative"]))
        # lpc's registry under the temp LP_HOME has no server left
        run = os.path.join(d["home"], "lp-home", "run")
        left = [f for f in os.listdir(run) if f.endswith(".json") and f != "api.json"] if os.path.isdir(run) else []
        self.assertEqual(left, [])

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_failing_command_exits_2_with_error(self):
        r, text = _measure(QUICK, env=_env(LPC_UNDER_TEST=FAKE_LPC, FAKE_LPC_FAIL="code"))
        self.assertEqual(r.returncode, 2)
        d = json.loads(text)
        self.assertEqual([e["step"] for e in d["errors"]], ["server"])
        self.assertIn("exit 1", d["errors"][0]["error"])
        self.assertEqual(d["metrics"]["version_ms"]["n"], 1)       # the other steps still measured

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_stop_failure_still_leaves_no_server(self):
        r, text = _measure(QUICK + ["--keep-home"], env=_env(LPC_UNDER_TEST=FAKE_LPC, FAKE_LPC_FAIL="stop"))
        self.assertEqual(r.returncode, 2)
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        steps = [e["step"] for e in d["errors"]]
        self.assertEqual(steps[0], "server")
        self.assertIn("cleanup", steps)
        self.assertTrue(any("killed pid" in e["error"] for e in d["errors"]), d["errors"])
        st = os.path.join(d["home"], "lp-home", "fake")
        for f in os.listdir(st):
            pid = json.load(open(os.path.join(st, f)))["pid"]
            self.assertTrue(_gone(pid), "server pid %s still running" % pid)

    def _assert_no_server_left(self, d):
        st = os.path.join(d["home"], "lp-home", "fake")
        for f in (os.listdir(st) if os.path.isdir(st) else []):
            pid = json.load(open(os.path.join(st, f)))["pid"]
            self.assertTrue(_gone(pid), "server pid %s still running" % pid)

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_url_that_never_answers_200_still_stops_the_server(self):
        r, text = _measure(QUICK + ["--keep-home", "--timeout", "2"], env=_env(LPC_UNDER_TEST=FAKE_LPC, FAKE_LPC_FAIL="ready"))
        self.assertEqual(r.returncode, 2)
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        self.assertEqual(d["errors"][0]["step"], "server")
        self.assertIn("never answered 200 in 2s", d["errors"][0]["error"])
        # --timeout bounds the ready wait too: the server step gave up after ~2 s (plus lpc's start), not the 60 s default.
        # Timed inside the step: the whole run also times python, import, --version, --help and an import profile first
        # (36 s on a slow macOS runner)
        self.assertLess(d["errors"][0]["secs"], 30, d["errors"][0])
        self.assertNotIn("token=", text)
        self._assert_no_server_left(d)
        self.assertEqual(os.listdir(os.path.join(d["home"], "lp-home", "fake")), [])   # cleanup's `lpc stop` ran

    @unittest.skipIf(IS_WIN, "the perf fakes are POSIX-only: the fake lpc's server is stopped and checked with POSIX signals (SIGTERM, kill 0)")
    def test_url_then_nonzero_exit_still_stops_the_server(self):
        r, text = _measure(QUICK + ["--keep-home"], env=_env(LPC_UNDER_TEST=FAKE_LPC, FAKE_LPC_FAIL="code_after"))
        self.assertEqual(r.returncode, 2)
        d = json.loads(text)
        self.addCleanup(shutil.rmtree, d["home"], True)
        self.assertEqual(d["errors"][0]["step"], "server")
        self.assertIn("exited 1", d["errors"][0]["error"])
        self._assert_no_server_left(d)
        self.assertEqual(os.listdir(os.path.join(d["home"], "lp-home", "fake")), [])

    def test_missing_lpc_command_exits_2_with_json(self):
        missing = os.path.join(self.tmp, "no-such-lpc")
        for args, env in ((["--lpc", missing], _env()), ([], _env(LPC_UNDER_TEST=missing))):
            r, text = _measure(QUICK + ["--no-server"] + args, env=env)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertNotIn(b"Traceback", r.stderr)
            d = json.loads(text)
            self.assertFalse(d["ok"])
            self.assertIn("not found", d["error"])

    def test_unrunnable_command_is_a_step_error(self):
        notexec = os.path.join(self.tmp, "lpc-noexec")
        with open(notexec, "w") as f:
            f.write("#!/bin/sh\necho\n")
        run = M.Runner([notexec], _env(), self.tmp, timeout=5)
        with self.assertRaises(M.StepError):
            run.run(["--version"])
        with self.assertRaises(M.StepError):
            run.open_until_200(self.tmp, track=[])
        with self.assertRaises(M.StepError):
            M.profile_imports([notexec], self.tmp, _env(), type("A", (), {"importtime_runs": 1, "timeout": 5, "top": 5}))

    def test_pid_alive(self):
        self.assertTrue(M.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(M.pid_alive(p.pid))

    def test_strict_fails_over_a_target(self):
        b = os.path.join(self.tmp, "b.json")
        with open(b, "w") as f:
            json.dump({"status": "target", "metrics": {"version_ms": {"ms": {"any": 0.001}}}}, f)
        args = QUICK + ["--no-server", "--budget", b]
        env = _env(LPC_UNDER_TEST=FAKE_LPC)
        r, text = _measure(args, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)                  # a target, not a gate
        self.assertEqual(json.loads(text)["over"], ["version_ms"])
        r, _ = _measure(args + ["--strict"], env=env)
        self.assertEqual(r.returncode, 1)

    def test_bad_lpc_folder_exits_2(self):
        r, _ = _measure(["--dry-run"], env=_env(LPC_UNDER_TEST=self.tmp))
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"no lp/lpc/main.py", r.stderr)


if __name__ == "__main__":
    unittest.main()
