"""lpc startup budgets on Linux (debian/alpine docker boxes) and Windows under wine: perf/linux/bench.py,
perf/linux/docker_perf.py, perf/linux/winlauncher.py, perf/budgets-linux.json and the recorded results.

Always: the budget file, the load gate, the budget comparison and the retry-once rule, the docker command (network off,
nice 19, 2 CPUs, the slice), the capped wine image setup, pip's Windows launcher, the hash checks, a real bench.py run
against this checkout's lpc (fake lpws), and a docker_perf run that the load gate skips.
LPC_PERF_REMOTE=1: the real thing on the perf host (perf/linux/remote.sh HEAD, kept out of the public export): passes when
every box is within budget; skips with the reason when the host load is at/above 30 or the host does not answer.
LPC_PERF_DOCKER=1 on a Linux host with docker: docker_perf.py right here, same pass/skip rule.
LPC_PERF_WINE=1 with wine installed: the wine box on this computer without docker (numbers reported, budgets not applied:
the budgets are for the docker boxes).
"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests"))
import banned_words  # noqa: E402  (the banned words themselves live in the non-exported tests/private/)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PL = os.path.join(ROOT, "perf", "linux")
BUDGETS = os.path.join(ROOT, "perf", "budgets-linux.json")
RESULTS = os.path.join(PL, "results-1.1.1.json")
DOC = os.path.join(ROOT, "docs", "release", "PERF-1.1.1.md")
IS_WIN = sys.platform.startswith("win")
ENVS = ("debian-py3.12", "alpine-py3.12", "wine-win64")
BUDGETED = ("version_ms", "doctor_json_ms", "spaces_ls_json_ms", "code_cold_ms", "code_reuse_ms")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = _load("lpc_docker_perf", os.path.join(PL, "docker_perf.py"))
B = _load("lpc_bench", os.path.join(PL, "bench.py"))
W = _load("lpc_winlauncher", os.path.join(PL, "winlauncher.py"))
MEAS = _load("lpc_measure_for_linux", os.path.join(ROOT, "perf", "lpc", "measure.py"))


class TestBudgetsFile(unittest.TestCase):
    def test_valid_and_complete(self):
        b = D.load_budgets(BUDGETS)
        self.assertEqual(b.get("runs"), 20)
        self.assertEqual(b.get("load_gate"), 30)
        for env in ENVS:
            self.assertIn(env, b["envs"])
            self.assertIn("image", b["envs"][env])
            for m in BUDGETED:
                lim = b["envs"][env]["metrics"].get(m)
                self.assertIsNotNone(lim, "%s %s has no budget" % (env, m))
                self.assertIn("p50", lim)
                self.assertIn("p95", lim)
                self.assertGreaterEqual(lim["p95"], lim["p50"], "%s %s: p95 budget below p50" % (env, m))

    def test_rejects_bad_files(self):
        for bad in ({}, {"envs": {}}, {"envs": {"x": {}}}, {"envs": {"x": {"metrics": {"m": {"p99": 3}}}}},
                    {"envs": {"x": {"metrics": {"m": {"p50": 0}}}}}, {"envs": {"x": {"metrics": {"m": {"p50": True}}}}}):
            with self.assertRaises(ValueError):
                D.check_budgets(bad)

    def test_images_match_the_driver(self):
        b = D.load_budgets(BUDGETS)
        for env in ENVS:
            self.assertEqual(b["envs"][env]["image"], D.IMAGES[env])


@unittest.skipUnless(os.path.isfile(RESULTS), "the recorded perf host results are not in this checkout")
class TestRecordedResults(unittest.TestCase):
    """The measured numbers behind the budgets (perf/linux/results-1.1.1.json) and the doc that shows them."""

    def setUp(self):
        with open(RESULTS) as f:
            self.res = json.load(f)
        self.b = D.load_budgets(BUDGETS)

    def test_twenty_runs_and_headroom(self):
        measured = [e for e, r in self.res["envs"].items() if r["status"] == "measured"]
        self.assertTrue(measured, "no box measured in the recorded results")
        for env in measured:
            r = self.res["envs"][env]
            mets = r["bench"]["metrics"]
            for m in BUDGETED:
                s = mets.get(m)
                self.assertIsNotNone(s, "%s: %s not measured" % (env, m))
                self.assertEqual(s["n"], 20, "%s %s: %d runs, want 20" % (env, m, s["n"]))
                lim = self.b["envs"][env]["metrics"][m]
                # headroom: a budget is at least 1.25x what was measured, so a busy (load < 30) host stays green;
                # except Linux reuse p50, which is held at the product target
                want50 = 1.25 * s["p50"]
                if m == "code_reuse_ms" and not env.startswith("wine"):
                    want50 = min(want50, self.b["reuse_target_ms"])
                self.assertGreaterEqual(lim["p50"], want50, "%s %s p50 budget has no headroom" % (env, m))
                self.assertGreaterEqual(lim["p95"], 1.25 * s["p95"], "%s %s p95 budget has no headroom" % (env, m))
            self.assertLess(r["load_before"], 30)

    def test_recorded_rows_within(self):
        for env, r in self.res["envs"].items():
            if r["status"] != "measured":
                continue
            rows = D.compare(env, r["bench"]["metrics"], self.b)
            self.assertEqual([x for x in rows if x["status"] != "within"], [], env)

    def test_no_host_details(self):
        blob = json.dumps(self.res).lower()
        for bad in ("t" + "430", "thinkpad", "xeon", "hostname", "192." + "168.", "token="):
            self.assertNotIn(bad, blob)

    @unittest.skipUnless(os.path.isfile(DOC), "the release doc is not in this checkout")
    def test_doc_has_the_table_and_owners(self):
        with open(DOC) as f:
            doc = f.read()
        for env in ENVS:
            self.assertIn(env, doc)
        self.assertIn("| box | metric | p50 ms | p95 ms |", doc)
        self.assertIn("Regressions", doc)
        self.assertIn("Owner", doc)


class TestLoadGate(unittest.TestCase):
    def test_gate(self):
        self.assertTrue(D.gate(12.5, 30)[0])
        ok, why = D.gate(30.0, 30)
        self.assertFalse(ok)
        self.assertIn("30", why)
        self.assertIn("not measured", why)
        self.assertFalse(D.gate(55, 30)[0])
        ok, why = D.gate(None, 30)
        self.assertTrue(ok)
        self.assertIn("unknown", why)

    def test_load1_reads_proc_format(self):
        with tempfile.NamedTemporaryFile("w", suffix=".loadavg", delete=False) as f:
            f.write("31.42 20.00 10.00 3/900 12345\n")
        try:
            self.assertEqual(D.load1(f.name), 31.42)
        finally:
            os.unlink(f.name)

    def test_load_watch_kills_at_40(self):
        calls = []
        real = D.subprocess.run
        D.subprocess.run = lambda cmd, **kw: calls.append(cmd)
        try:
            w = D.LoadWatch("lpcperf-x-debian", 40, every=0.01, reader=lambda: 41.0)
            w.start()
            w.join(2)
        finally:
            D.subprocess.run = real
        self.assertEqual(w.killed_at, 41.0)
        self.assertEqual(calls, [["docker", "kill", "lpcperf-x-debian"]])

    def test_driver_skips_above_gate(self):
        """A real docker_perf.py run with the gate at 0: nothing runs, every box says why, exit 3."""
        if D.load1() is None:
            # checked first: without a load average the gate passes and the driver would download and run docker
            self.skipTest("no load average on this host")
        st = tempfile.mkdtemp(prefix="lpcperf-test-")
        try:
            r = subprocess.run([sys.executable, os.path.join(PL, "docker_perf.py"), "--stage", st, "--max-load", "0.000001"],
                               capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 3, r.stderr.decode())
            res = json.loads(r.stdout)
            self.assertEqual(sorted(res["envs"]), sorted(ENVS))
            for env, e in res["envs"].items():
                self.assertEqual(e["status"], "skipped")
                self.assertIn("load gate", e["reason"])
            self.assertTrue(os.path.isfile(os.path.join(st, "results.json")))
            self.assertFalse(os.path.exists(os.path.join(st, "bin-linux")), "skipped run still staged binaries")
        finally:
            shutil.rmtree(st)


class TestCompare(unittest.TestCase):
    B = {"envs": {"debian-py3.12": {"metrics": {"version_ms": {"p50": 100, "p95": 150}, "code_cold_ms": {"p50": 300}}}}}

    def test_rows(self):
        rows = D.compare("debian-py3.12", {"version_ms": {"p50": 90.0, "p95": 160.0}}, self.B)
        by = {(r["metric"], r["stat"]): r for r in rows}
        self.assertEqual(by[("version_ms", "p50")]["status"], "within")
        self.assertEqual(by[("version_ms", "p95")]["status"], "over")
        self.assertEqual(by[("version_ms", "p95")]["ratio"], round(160 / 150, 3))
        self.assertEqual(by[("code_cold_ms", "p50")]["status"], "missing")
        self.assertEqual(D.compare("alpine-py3.12", {}, self.B), [])

    def test_propose_headroom(self):
        res = {"envs": {"debian-py3.12": {"status": "measured", "bench": {"metrics": {
                    "version_ms": {"n": 20, "p50": 66.4, "p95": 68.6}, "stop_ms": {"n": 0}}}},
                "wine-win64": {"status": "measured", "bench": {"metrics": {"version_ms": {"n": 20, "p50": 514.1, "p95": 540.3}}}},
                "alpine-py3.12": {"status": "skipped", "reason": "load"}}}
        p = D.propose(res)
        self.assertEqual(p["debian-py3.12"], {"version_ms": {"p50": 100, "p95": 130}})   # 99.6 -> 100, 120.05 -> 130
        self.assertEqual(p["wine-win64"], {"version_ms": {"p50": 850, "p95": 1100}})     # 822.6 -> 850, 1080.6 -> 1100
        self.assertNotIn("alpine-py3.12", p)

    def test_markdown(self):
        res = {"envs": {"debian-py3.12": {"status": "measured", "bench": {"metrics": {
            "version_ms": {"n": 20, "p50": 90.0, "p95": 160.0}, "python_floor_ms": {"n": 20, "p50": 10.0, "p95": 12.0}}},
            "budget": D.compare("debian-py3.12", {"version_ms": {"p50": 90.0, "p95": 160.0}}, self.B)},
            "wine-win64": {"status": "skipped", "reason": "host load 44.0 is at or above the gate 30"}}}
        md = D.markdown(res)
        self.assertIn("| debian-py3.12 | version_ms | 90.0 | 160.0 | 100 / 150 | OVER |", md)
        self.assertIn("| debian-py3.12 | python_floor_ms | 10.0 | 12.0 | - / - | reference |", md)
        self.assertIn("| wine-win64 | (all) | | | | skipped: host load 44.0", md)


class TestRetryOnce(unittest.TestCase):
    """A row over budget fails only when the box, measured again, is over on it too (p95 of 20 rests on 1-2 samples)."""
    B = {"envs": {"wine-win64": {"metrics": {"version_ms": {"p50": 850, "p95": 1100}, "stop_ms": {"p50": 2100, "p95": 3300}}}}}

    def _box(self, mets):
        r = {"status": "measured", "bench": {"metrics": mets}}
        r["budget"] = D.compare("wine-win64", mets, self.B)
        r["over"] = ["%s %s" % (x["metric"], x["stat"]) for x in r["budget"] if x["status"] == "over"]
        return r

    def test_lone_outlier_is_confirmed_away(self):
        r = self._box({"version_ms": {"n": 20, "p50": 473.0, "p95": 1462.0}, "stop_ms": {"n": 20, "p50": 1300.0, "p95": 1700.0}})
        self.assertEqual(r["over"], ["version_ms p95"])
        D.confirm(r, self._box({"version_ms": {"n": 20, "p50": 480.0, "p95": 560.0}, "stop_ms": {"n": 20, "p50": 1290.0, "p95": 1650.0}}))
        self.assertEqual(r["over"], [])
        self.assertEqual(r["over_first_run"], ["version_ms p95"])
        self.assertEqual(r["retry"]["metrics"]["version_ms"]["p95"], 560.0)
        row = [x for x in r["budget"] if (x["metric"], x["stat"]) == ("version_ms", "p95")][0]
        self.assertEqual(row["status"], "within-retry")
        self.assertIn("within on retry", D.markdown({"envs": {"wine-win64": r}}))

    def test_real_regression_stays_over(self):
        r = self._box({"version_ms": {"n": 20, "p50": 900.0, "p95": 1462.0}})
        D.confirm(r, self._box({"version_ms": {"n": 20, "p50": 910.0, "p95": 1200.0}}))
        self.assertEqual(sorted(r["over"]), ["version_ms p50", "version_ms p95"])
        self.assertIn("OVER", D.markdown({"envs": {"wine-win64": r}}))

    def test_failed_retry_confirms_nothing_away(self):
        r = self._box({"version_ms": {"n": 20, "p50": 473.0, "p95": 1462.0}})
        D.confirm(r, {"status": "failed", "reason": "box died"})
        self.assertEqual(r["over"], ["version_ms p95"])

    def _main(self, boxes, extra=()):
        """docker_perf.main with measure() faked: returns the exit code and the number of measure calls."""
        st = tempfile.mkdtemp(prefix="lpcperf-test-")
        calls = []
        real = (D.measure, D.stage_bins, D.stage_lpc_script, D.load1, D.has_slice, D.ensure_image)

        def fake_measure(env, a, run_id, slice_name, budgets):
            calls.append(run_id)
            r = boxes[len(calls) - 1]
            r = json.loads(json.dumps(r))
            r["budget"] = D.compare(env, r["bench"]["metrics"], budgets)
            r["over"] = ["%s %s" % (x["metric"], x["stat"]) for x in r["budget"] if x["status"] == "over"]
            r["missing"] = ["%s %s" % (x["metric"], x["stat"]) for x in r["budget"] if x["status"] == "missing"]
            return r
        D.measure, D.stage_bins, D.stage_lpc_script = fake_measure, lambda *a, **k: {}, lambda *a, **k: None
        D.load1, D.has_slice, D.ensure_image = (lambda *a: 1.0), (lambda *a: False), (lambda *a, **k: None)
        try:
            with open(os.devnull, "w") as dn:
                old, sys.stdout = sys.stdout, dn
                try:
                    rc = D.main(["--stage", st, "--envs", "debian-py3.12", "--budgets", self.bf] + list(extra))
                finally:
                    sys.stdout = old
            return rc, calls
        finally:
            D.measure, D.stage_bins, D.stage_lpc_script, D.load1, D.has_slice, D.ensure_image = real
            shutil.rmtree(st)

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lpcperf-test-")
        self.bf = os.path.join(self.d, "b.json")
        with open(self.bf, "w") as f:
            json.dump({"envs": {"debian-py3.12": {"metrics": {"version_ms": {"p50": 100, "p95": 130},
                                                               "code_cold_ms": {"p50": 180}}}}}, f)

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_main_retries_and_exit_codes(self):
        ok = {"status": "measured", "bench": {"metrics": {"version_ms": {"n": 20, "p50": 66.0, "p95": 70.0},
                                                          "code_cold_ms": {"n": 20, "p50": 110.0, "p95": 120.0}}}}
        spike = json.loads(json.dumps(ok))
        spike["bench"]["metrics"]["version_ms"]["p95"] = 400.0
        slow = json.loads(json.dumps(ok))
        slow["bench"]["metrics"]["version_ms"]["p50"] = 150.0
        rc, calls = self._main([ok])
        self.assertEqual((rc, len(calls)), (0, 1))                          # within: measured once
        rc, calls = self._main([spike, ok])
        self.assertEqual((rc, len(calls)), (0, 2))                          # one spike: retried, then green
        self.assertTrue(calls[1].endswith("r"))
        rc, calls = self._main([slow, slow])
        self.assertEqual((rc, len(calls)), (1, 2))                          # over twice: red
        rc, calls = self._main([spike], extra=["--no-retry"])
        self.assertEqual((rc, len(calls)), (1, 1))
        nocode = json.loads(json.dumps(ok))
        del nocode["bench"]["metrics"]["code_cold_ms"]
        rc, calls = self._main([nocode])
        self.assertEqual(rc, 2)                                             # a budgeted metric not measured is not green


class TestDockerCommand(unittest.TestCase):
    def test_linux_box(self):
        name, argv = D.docker_argv("alpine-py3.12", "r1", "/st", "/src-x", 20, 2, slice_name="perf.slice")
        self.assertEqual(name, "lpcperf-r1-alpine-py312")
        self.assertEqual(argv[:5], ["nice", "-n", "19", "ionice", "-c3"])
        s = " ".join(argv)
        for want in ("--network none", "--cpus 2", "--cgroup-parent=perf.slice", "--rm", "--init", "--label lpcperf=1",
                     "-v /src-x:/src:ro", "-v /st/bin-linux:/lpbin:ro", "-v /st/lpcbin:/lpcbin:ro", "python:3.12-alpine",
                     "no-new-privileges"):
            self.assertIn(want, s)
        self.assertEqual(argv[-6:-2], ["nice", "-n", "19", "sh"])      # everything in the box runs at nice 19
        script = argv[-1]
        self.assertTrue(script.startswith("exec python3 /src/perf/linux/bench.py"))
        for want in ("--env alpine-py3.12", "-n 20", "--warmup 2", "--lpc /lpcbin/lpc", "--bin-dir /lpbin",
                     "--python /usr/local/bin/python3", "--pythonpath /src"):
            self.assertIn(want, script)
        self.assertNotIn("--wine", script)

    def test_no_slice_when_host_has_none(self):
        _n, argv = D.docker_argv("debian-py3.12", "r1", "/st", "/src", 20, 2)
        self.assertNotIn("--cgroup-parent", " ".join(argv))
        self.assertIn("python:3.12-slim", argv)

    def test_wine_box(self):
        _n, argv = D.docker_argv("wine-win64", "r1", "/st", "/src", 20, 2)
        s = " ".join(argv)
        for want in ("-v /st/bin-win:/lpwin:ro", "-v /st/winpy:/opt/winpy:ro", "WINEPREFIX=/tmp/wp", D.WINE_IMAGE):
            self.assertIn(want, s)
        script = argv[-1]
        self.assertIn("wineboot -i", script)
        self.assertIn("wineserver -p", script)
        self.assertIn('--wine "$W"', script)
        self.assertIn("--lpc /lpwin/lpc.exe", script)
        self.assertIn("--bin-dir /lpwin", script)
        self.assertNotIn("__WINE__", script)
        self.assertEqual(argv[-6:-2], ["nice", "-n", "19", "sh"])      # wineboot and wineserver at nice 19 too
        self.assertLess(argv.index("nice", 5), argv.index("sh", 5))

    def test_wine_image_setup_is_capped(self):
        """The wine image is made in a capped container (2 CPUs, the slice, nice 19 inside), never with docker build,
        under the load watch, and the setup container is removed."""
        argv = D.wine_build_argv("lpcperf-build-x", "perf.slice")
        s = " ".join(argv)
        for want in ("--cpus 2", "--cgroup-parent=perf.slice", "--label lpcperf=1", D.WINE_BASE):
            self.assertIn(want, s)
        self.assertEqual(argv[:5], ["nice", "-n", "19", "ionice", "-c3"])
        self.assertEqual(argv[-7:-2], [D.WINE_BASE, "nice", "-n", "19", "sh"])
        self.assertNotIn("build", argv)
        calls = []

        class R:
            def __init__(self, rc):
                self.returncode, self.stdout, self.stderr = rc, b"", b""

        def run(cmd, **kw):
            calls.append(cmd)
            return R(1 if cmd[:3] == ["docker", "image", "inspect"] else 0)
        self.assertEqual(D.ensure_image("wine-win64", slice_name="perf.slice", run=run), D.WINE_IMAGE)
        self.assertEqual(calls[0], ["docker", "image", "inspect", D.WINE_IMAGE])
        self.assertIn("--cpus", calls[1])
        self.assertEqual(calls[2][:2], ["docker", "commit"])
        self.assertIn("ENV WINEDEBUG=-all", calls[2])
        self.assertEqual(calls[2][-1], D.WINE_IMAGE)
        name = calls[1][calls[1].index("--name") + 1]
        self.assertTrue(name.startswith("lpcperf-build-"))
        self.assertEqual(calls[3], ["docker", "rm", "-f", name])
        calls.clear()

        def run_fail(cmd, **kw):
            calls.append(cmd)
            return R(1 if cmd[:3] == ["docker", "image", "inspect"] or "--cpus" in cmd else 0)
        with self.assertRaises(D.SetupError):
            D.ensure_image("wine-win64", run=run_fail)
        self.assertEqual(calls[-1][:3], ["docker", "rm", "-f"])     # removed on failure too
        self.assertFalse(any(c[:2] == ["docker", "commit"] for c in calls))

    def test_dry_run(self):
        st = tempfile.mkdtemp(prefix="lpcperf-test-")
        try:
            r = subprocess.run([sys.executable, os.path.join(PL, "docker_perf.py"), "--stage", st, "--dry-run",
                                "--max-load", "100000"], capture_output=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            res = json.loads(r.stdout)
            self.assertEqual([p["env"] for p in res["plan"]], list(ENVS))
        finally:
            shutil.rmtree(st)

    def test_unknown_env(self):
        r = subprocess.run([sys.executable, os.path.join(PL, "docker_perf.py"), "--stage", "/nonexistent-x", "--envs", "fedora"],
                           capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"unknown env", r.stderr)


class TestStaging(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lpcperf-test-")

    def tearDown(self):
        shutil.rmtree(self.d)

    def _bins(self, tamper=False):
        bins = os.path.join(self.d, "bins")
        os.makedirs(bins)
        lines = []
        for n, body in (("lpws-linux-x64", b"\x7fELF-linux"), ("lpws-windows-x64.exe", b"MZ-windows")):
            with open(os.path.join(bins, n), "wb") as f:
                f.write(body)
            lines.append("%s  %s" % (hashlib.sha256(body).hexdigest(), n))
        if tamper:
            with open(os.path.join(bins, "lpws-linux-x64"), "ab") as f:
                f.write(b"x")
        with open(os.path.join(bins, "SHA256SUMS"), "w") as f:
            f.write("\n".join(lines) + "\n")
        return bins

    def test_bins_hash_checked(self):
        st = os.path.join(self.d, "stage")
        got = D.stage_bins(st, self._bins())
        self.assertEqual(sorted(got), ["lpws-linux-x64", "lpws-windows-x64.exe"])
        self.assertTrue(os.access(os.path.join(st, "bin-linux", "lpws"), os.X_OK))
        self.assertTrue(os.path.isfile(os.path.join(st, "bin-win", "lpws.exe")))

    def test_tampered_bin_refused(self):
        with self.assertRaises(D.SetupError):
            D.stage_bins(os.path.join(self.d, "stage"), self._bins(tamper=True))

    def test_missing_sums_refused(self):
        os.makedirs(os.path.join(self.d, "empty"))
        with self.assertRaises(D.SetupError):
            D.stage_bins(os.path.join(self.d, "stage"), os.path.join(self.d, "empty"))

    def test_lpc_script_is_pips(self):
        p = D.stage_lpc_script(self.d)
        with open(p) as f:
            body = f.read()
        self.assertTrue(body.startswith("#!/usr/local/bin/python3\n"))
        self.assertIn("from lp.lpc.main import entry", body)
        self.assertIn("sys.exit(entry())", body)
        self._entry_matches_pyproject()

    def _entry_matches_pyproject(self):
        with open(os.path.join(ROOT, "pyproject.toml")) as f:
            self.assertIn('lpc = "lp.lpc.main:entry"', f.read())

    def test_winpy_zip_pinned(self):
        z = os.path.join(self.d, "py.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("python.exe", b"MZ")
        with self.assertRaises(D.SetupError):
            D.stage_winpy(os.path.join(self.d, "stage"), "/src", "/opt/winpy", zip_path=z)

    def test_winpath(self):
        self.assertEqual(D.winpath("/opt/winpy/python.exe"), "Z:\\opt\\winpy\\python.exe")
        self.assertEqual(B.winpath("/src"), "Z:\\src")
        self.assertEqual(B.winpath("/st/bin-win/lpc.exe"), "Z:\\st\\bin-win\\lpc.exe")
        self.assertTrue(B.winpath("rel").startswith("Z:"))


class TestWinLauncher(unittest.TestCase):
    FAKE = b"MZ" + b"\0" * 62 + b"launcher"

    def test_layout_is_launcher_shebang_zip(self):
        data = W.build(self.FAKE, "Z:\\opt\\winpy\\python.exe")
        self.assertTrue(data.startswith(self.FAKE))
        rest = data[len(self.FAKE):]
        self.assertTrue(rest.startswith(b"#!Z:\\opt\\winpy\\python.exe\r\n"))
        with zipfile.ZipFile(io.BytesIO(data)) as z:        # zip readers find the archive from the end
            main = z.read("__main__.py").decode()
        self.assertIn("from lp.lpc.main import entry", main)
        self.assertIn("sys.exit(entry())", main)

    def test_spaces_quoted(self):
        data = W.build(self.FAKE, "C:\\Program Files\\Py\\python.exe")
        self.assertIn(b'#!"C:\\Program Files\\Py\\python.exe"\r\n', data)

    def test_not_an_exe_refused(self):
        with self.assertRaises(W.LauncherError):
            W.build(b"#!/bin/sh", "python.exe")

    def test_wheel_sha_pinned(self):
        d = tempfile.mkdtemp(prefix="lpcperf-test-")
        try:
            class R:
                def read(self):
                    return b"not the pip wheel"
            with self.assertRaises(W.LauncherError):
                W.wheel_launcher(d, opener=lambda url, timeout=None: R())
        finally:
            shutil.rmtree(d)

    def test_real_launcher_when_pip_has_one(self):
        b = W.local_launcher()
        if not b:
            self.skipTest("this python's pip has no t64.exe (Debian strips it)")
        data = W.build(b, "Z:\\opt\\winpy\\python.exe")
        self.assertEqual(data[:2], b"MZ")


@unittest.skipIf(IS_WIN, "the fake lpws is a sh script")
class TestBenchRealRun(unittest.TestCase):
    """bench.py for real: this checkout's lpc (python -m lp.lpc.main), the fake lpws, 2 runs + 1 warm-up."""

    def test_run(self):
        d = tempfile.mkdtemp(prefix="lpcperf-test-")
        try:
            bindir = MEAS.make_fake_bindir(os.path.join(d, "bin"), os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py"),
                                           sys.executable)
            out = os.path.join(d, "r.json")
            r = subprocess.run([sys.executable, os.path.join(PL, "bench.py"), "--env", "test", "-n", "2", "--warmup", "1",
                                "--bin-dir", bindir, "--out", out], capture_output=True, timeout=300,
                               env={k: v for k, v in os.environ.items() if not k.startswith("LPC_")})
            self.assertEqual(r.returncode, 0, r.stdout.decode()[-2000:] + r.stderr.decode()[-1000:])
            res = json.loads(r.stdout)
            self.assertTrue(res["ok"])
            with open(out) as f:
                self.assertEqual(json.load(f)["metrics"].keys(), res["metrics"].keys())
            for m in ("python_floor_ms", "lpws_version_ms", "version_ms", "doctor_json_ms", "spaces_ls_json_ms",
                      "code_cold_ms", "code_reuse_ms", "stop_ms"):
                self.assertEqual(res["metrics"][m]["n"], 2, m)
                self.assertGreater(res["metrics"][m]["p50"], 0)
            self.assertNotIn("#", res.get("url_example", ""))
            self.assertEqual(set(res["machine"]) - {"wine"}, {"os", "os_release", "arch", "python", "distro"})
        finally:
            shutil.rmtree(d)

    def test_run_timed_no_poll_grid_and_timeout(self):
        """run_timed: the exit code, a kill on timeout, and no 50 ms wait(timeout) polling grid in the numbers."""
        rc, ms = B.run_timed([sys.executable, "-c", "import sys; sys.exit(3)"], 30)
        self.assertEqual(rc, 3)
        with self.assertRaises(subprocess.TimeoutExpired):
            B.run_timed([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
        # with subprocess's polling wait a 60 ms child is seen at ~100 ms (50 ms sleeps); a plain wait sees ~60 + start.
        # Interleaved and the fastest of 7 each: a busy runner (hosted Intel Mac: 95.07 from 3 runs) only adds time.
        fast, floors = [], []
        for _ in range(7):
            fast.append(B.run_timed([sys.executable, "-c", "import time; time.sleep(0.06)"], 30)[1])
            floors.append(B.run_timed([sys.executable, "-c", "pass"], 30)[1])
        floor = min(floors)
        self.assertLess(min(fast) - floor, 95, (fast, floor))

    def test_measure_run_cmd_timeout(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            MEAS.run_cmd([sys.executable, "-c", "import time; time.sleep(30)"], cwd=ROOT, env=dict(os.environ), timeout=0.5)
        r = MEAS.run_cmd([sys.executable, "-c", "print('hi')"], cwd=ROOT, env=dict(os.environ), timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"hi"))
        r = MEAS.run_cmd([sys.executable, "-c", "import sys; sys.stderr.write('e'); sys.exit(4)"], cwd=ROOT, env=dict(os.environ), timeout=30)
        self.assertEqual((r.returncode, r.stderr), (4, b"e"))

    def test_measure_run_cmd_grandchild_holding_the_pipe(self):
        """A child left on stdout/stderr must not hold run_cmd past its timeout (subprocess.run's behaviour)."""
        for cmd in (["sh", "-c", "sleep 6 & echo hi"], ["sh", "-c", "sleep 6 & sleep 30"]):
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                MEAS.run_cmd(cmd, cwd=ROOT, env=dict(os.environ), timeout=1)
            self.assertLess(time.monotonic() - t0, 3.0, cmd)

    def test_failure_is_exit_2_with_json(self):
        r = subprocess.run([sys.executable, os.path.join(PL, "bench.py"), "--lpc", "/nonexistent/lpc", "-n", "1",
                            "--warmup", "0", "--no-server"], capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 2)
        res = json.loads(r.stdout)
        self.assertFalse(res["ok"])
        self.assertTrue(any(e["step"] == "version_ms" for e in res["errors"]))

    def test_dry_run(self):
        r = subprocess.run([sys.executable, os.path.join(PL, "bench.py"), "--dry-run", "--env", "x"], capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        names = [s["name"] for s in json.loads(r.stdout)["plan"]["steps"]]
        self.assertEqual(names, ["python_floor_ms", "lpws_version_ms", "version_ms", "doctor_json_ms", "spaces_ls_json_ms",
                                 "code_cold_ms", "code_reuse_ms", "stop_ms"])


def _judge(test, rc, res):
    envs = res.get("envs") or {}
    if rc == 4:
        test.skipTest("perf host unreachable")
    if rc == 3:
        test.skipTest("; ".join("%s: %s" % (e, v.get("reason")) for e, v in envs.items()))
    test.assertNotEqual(rc, 2, json.dumps({e: v.get("reason") for e, v in envs.items()}) + res.get("error", ""))
    over = {e: v.get("over") for e, v in envs.items() if v.get("over")}
    test.assertEqual(rc, 0, "over budget: %s\n%s" % (over, D.markdown(res)))
    test.assertTrue(any(v["status"] == "measured" for v in envs.values()))


@unittest.skipUnless(os.environ.get("LPC_PERF_REMOTE") == "1", "set LPC_PERF_REMOTE=1 to measure on the perf host (docker boxes)")
class TestRemoteHost(unittest.TestCase):
    def test_budgets_on_perf_host(self):
        script = os.path.join(PL, "remote.sh")
        if not os.path.isfile(script):
            self.skipTest("perf/linux/remote.sh is not in this checkout")
        out = tempfile.mkdtemp(prefix="lpcperf-remote-")
        try:
            r = subprocess.run(["bash", script, os.environ.get("LPC_PERF_COMMIT", "HEAD"), out],
                               capture_output=True, timeout=7200)
            try:
                with open(os.path.join(out, "results.json")) as f:
                    res = json.load(f)
            except (OSError, ValueError):
                res = {}
            md = os.path.join(out, "results.md")
            if os.path.isfile(md):
                with open(md) as f:
                    sys.stderr.write("\n" + f.read() + "\n")
            _judge(self, r.returncode, res)
        finally:
            shutil.rmtree(out)


@unittest.skipUnless(os.environ.get("LPC_PERF_DOCKER") == "1" and sys.platform.startswith("linux") and shutil.which("docker"),
                     "set LPC_PERF_DOCKER=1 on a Linux host with docker")
class TestDockerHere(unittest.TestCase):
    def test_budgets_here(self):
        st = tempfile.mkdtemp(prefix="lpcperf-docker-")
        try:
            r = subprocess.run([sys.executable, os.path.join(PL, "docker_perf.py"), "--stage", st], capture_output=True, timeout=7200)
            with open(os.path.join(st, "results.json")) as f:
                res = json.load(f)
            _judge(self, r.returncode, res)
        finally:
            shutil.rmtree(st)


@unittest.skipUnless(os.environ.get("LPC_PERF_WINE") == "1" and (shutil.which("wine64") or shutil.which("wine")),
                     "set LPC_PERF_WINE=1 with wine installed")
class TestWineHere(unittest.TestCase):
    def test_wine_box_local(self):
        mine = not os.environ.get("LPC_PERF_WINE_STAGE")
        st = os.environ.get("LPC_PERF_WINE_STAGE") or tempfile.mkdtemp(prefix="lpcperf-wine-")
        if mine:
            self.addCleanup(shutil.rmtree, st, True)        # the stage this test made (wineprefix, Python zip), nothing else
        r = subprocess.run([sys.executable, os.path.join(PL, "docker_perf.py"), "--stage", st, "--mode", "local",
                            "--envs", "wine-win64", "-n", os.environ.get("LPC_PERF_WINE_RUNS", "3"), "--warmup", "1",
                            "--max-load", "100000"] + (["--bins", os.environ["LPC_PERF_BINS"]] if os.environ.get("LPC_PERF_BINS") else []),
                           capture_output=True, timeout=3600)
        with open(os.path.join(st, "results.json")) as f:
            res = json.load(f)
        e = res["envs"]["wine-win64"]
        self.assertEqual(e["status"], "measured", e.get("reason"))
        for m in ("version_ms", "doctor_json_ms", "spaces_ls_json_ms", "code_cold_ms", "code_reuse_ms", "lpws_version_ms"):
            self.assertGreater(e["bench"]["metrics"][m]["n"], 0, m)


class TestPublicFilesClean(unittest.TestCase):
    """perf files that go into the public export carry no host names, internal slices or private addresses
    (perf/linux/remote.sh, the recorded results and the release doc are kept out by scripts/export-oss.sh)."""
    BAD = ("lpd-" + "internal", "HELPER" + "-RULES", "192." + "168.")   # host names, private domains: banned_words below

    def test_no_internal_details(self):
        files = [os.path.join(PL, f) for f in sorted(os.listdir(PL)) if f.endswith((".py", ".md", "Dockerfile"))]
        files += [BUDGETS, os.path.join(ROOT, "perf", "lpc", "measure.py"), os.path.abspath(__file__)]
        for p in files:
            with open(p, encoding="utf-8") as f:
                text = f.read().lower()
            for bad in self.BAD:
                self.assertNotIn(bad.lower(), text, "%s mentions %s" % (os.path.relpath(p, ROOT), bad))
            self.assertEqual(banned_words.found(text), [], os.path.relpath(p, ROOT))

    def test_export_keeps_the_internal_files_out(self):
        exp = os.path.join(ROOT, "scripts", "export-oss.sh")
        if not os.path.isfile(exp):
            self.skipTest("not in the private checkout")
        with open(exp) as f:
            text = f.read()
        for rel in ("perf/linux/remote.sh", "perf/linux/results-*.json", "docs/release/PERF-1.1.1.md"):
            self.assertIn('"%s"' % rel, text)


if __name__ == "__main__":
    unittest.main()
