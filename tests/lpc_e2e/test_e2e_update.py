"""End to end: the real `lpc update --version X`, `lpc doctor --fetch` and `lpc version --json` (python -m lp.lpc.main, a
subprocess, or LPC_UNDER_TEST) against a fake binaries release server (tests/fakes/fake_release_server.py, via
LPC_MANIFEST_URL), each run in a fresh temp HOME / LP_HOME. Nothing goes to GitHub or the internet.

What is checked:
  cache layout     LP_HOME/bin/<version>/lpws (+ .exe on Windows), current.json {version, manifest, files{key: path, sha256,
                   size}}, the binary byte-for-byte, executable, runnable; `lpc version --json` and `lpc doctor --json` see it
  refusals         a tampered file (sha256), a truncated file (size), a 404: a failure exit, nothing new installed, the
                   binary installed before still there, still verified and still the current one
  no partial exe   after every failure no file under LP_HOME/bin is executable except the binaries installed before
                   (a kept resume part is fine, executable is not)
  network words    a closed server, a cut download: exit 12 "network" and one plain sentence (no urllib text)
  resume           a download cut mid-file resumes with a Range request (in the same run, and in the next run)
  slow first byte  a slow but answering server still works; one that never sends the first byte is given up in time

Product gaps are marked @gap("<id>") (GAPS below, one owner each): an expected failure until the owner fixes it. Gaps
whose fix is lp/lpc/netfetch.py (branch lpc/wf-off-fetch-timeouts: timeouts, resume, plain words) switch to plain tests by
themselves once that module is in the lpc under test; the others turn into an "unexpected success" when fixed: then drop
the marker and the GAPS entry. LPC_GAP_SHOW=1 runs every @gap test as a plain test.

Run: python -m unittest tests.lpc_e2e.test_e2e_update        (about 40 s)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

try:
    from . import run
    from ..fakes.fake_release_server import FakeRelease
except ImportError:          # run as a plain script
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from tests.lpc_e2e import run
    from tests.fakes.fake_release_server import FakeRelease

IS_WIN = os.name == "nt"
EXIT = {"ok": 0, "error": 1, "usage": 2, "not_found": 6, "network": 12}
V1, V2 = "9.9.9", "9.9.10"

OFFLINE_RE = re.compile(r"not answering|offline|unreachable|not reachable|could not reach|cannot reach|can't reach|"
                        r"did not answer|no answer|is down|not available right now|broke off|stalled|timed out|"
                        r"no such file|too slow", re.I)
RAW_ERR_RE = re.compile(r"<urlopen error|\[Errno -?\d+\]|HTTP Error \d{3}|ConnectionRefusedError|socket\.timeout|"
                        r"URLError\(|RemoteDisconnected|IncompleteRead|http\.client\.")

# id -> owner (LPC-BRIEF.md file ownership), files, now, want, fixed_by ("netfetch": lp/lpc/netfetch.py fixes it)
GAPS = {
    "OFF-01": {"owner": "M0", "files": ["lp/lpc/binaries.py (fetch_manifest, download_verified)"], "fixed_by": "netfetch",
               "now": "a closed release server: the message carries urllib's text ('<urlopen error [Errno 61] ...>')",
               "want": "one plain sentence that the download server is not answering (same as offline_gaps OFF-01)"},
    "OFF-03": {"owner": "M0", "files": ["lp/lpc/cmd_update.py"], "fixed_by": "netfetch",
               "now": "lpc update exits 1 'error' when the manifest server cannot be reached",
               "want": "exit 12 network (same as offline_gaps OFF-03)"},
    "UPD-01": {"owner": "M0", "files": ["lp/lpc/binaries.py (download_verified)", "lp/lpc/cmd_update.py"],
               "fixed_by": "netfetch",
               "now": "a download cut mid-file (connection closed before Content-Length): exit 1 with "
                      "'IncompleteRead(...)' in the message",
               "want": "exit 12 network, a plain sentence that the connection broke off"},
    "UPD-02": {"owner": "M0", "files": ["lp/lpc/binaries.py (download_verified)"], "fixed_by": "netfetch",
               "now": "no resume: the part file (<dest>.<pid>.part) is deleted on any failure, a cut is not retried in the "
                      "run, and the next run downloads from byte 0",
               "want": "keep <dest>.part (not executable) after a network break, retry it in the run and resume it in the "
                       "next run with Range: bytes=N-"},
    "UPD-03": {"owner": "M0", "files": ["lp/lpc/binaries.py (download_verified urlopen timeout=60)"], "fixed_by": "netfetch",
               "now": "a file server that accepts and never sends the first byte holds lpc update for up to 60 s per read",
               "want": "a first-byte timeout (a few seconds, LPC_NET_FIRST_S), then exit 12 with a plain sentence"},
    "UPD-04": {"owner": "M0", "files": ["lp/lpc/binaries.py", "lp/lpc/cmd_update.py"], "fixed_by": "netfetch",
               "now": "a 404 (the version was never released, or a file is missing) exits 1 with 'HTTP Error 404: Not Found'",
               "want": "a plain sentence; exit 6 not_found (lpc update's spec lists it) or 12 network"},
    "UPD-05": {"owner": "M0", "files": ["lp/lpc/binaries.py (manifest_url, update)"], "fixed_by": None,
               "now": "lpc update --version 9.9.9 installs whatever version the manifest says (LPC_MANIFEST_URL ignores "
                      "--version), e.g. 9.9.8, and reports exit 0",
               "want": "refuse a manifest whose version is not the one asked for (exit 1, names both versions)"},
    "UPD-06": {"owner": "M0", "files": ["lp/lpc/cmd_doctor.py (run --fetch)"], "fixed_by": None,
               "now": "lpc doctor --fetch turns every BinError into exit 12 network, also a sha256 refusal of a tampered file",
               "want": "exit 12 only when the server cannot be reached; a refused (tampered/short) file is exit 1 error"},
}


def _has_netfetch():
    if os.environ.get("LPC_UNDER_TEST"):
        code = None
    else:
        code = "import lp.lpc.netfetch"
    if code is None:
        return bool(os.environ.get("LPC_E2E_NETFETCH"))     # an installed lpc: say so explicitly
    try:
        r = subprocess.run([run.python(), "-c", code], env=dict(os.environ, PYTHONPATH=run.pythonpath()),
                           capture_output=True, timeout=60, cwd=tempfile.gettempdir())
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


HAS_NETFETCH = _has_netfetch()


def gap(gap_id):
    """An expected failure until GAPS[gap_id]'s owner fixes it (netfetch gaps: until lp/lpc/netfetch.py is there)."""
    g = GAPS[gap_id]

    def wrap(fn):
        fixed = g["fixed_by"] == "netfetch" and HAS_NETFETCH
        if not fixed and not os.environ.get("LPC_GAP_SHOW"):
            fn = unittest.expectedFailure(fn)
        fn.gap_id = gap_id
        return fn
    return wrap


def exe(name):
    return name + ".exe" if IS_WIN else name


def parse_json(text):
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


_TMP = {}


def setUpModule():
    _TMP["root"] = tempfile.mkdtemp(prefix="lpc-e2e-update-")
    _TMP["n"] = 0


def tearDownModule():
    root = _TMP.get("root")
    if root and os.path.basename(root).startswith("lpc-e2e-update-"):
        shutil.rmtree(root, ignore_errors=True)


def new_home():
    _TMP["n"] += 1
    h = os.path.join(_TMP["root"], "h%02d" % _TMP["n"])
    os.makedirs(h)
    return h


class Lpc:
    """One temp HOME/LP_HOME and the lpc under test pointed at a fake release."""

    def __init__(self, home=None):
        self.home = home or new_home()
        self.lp_home = os.path.join(self.home, ".logicpacks")
        self.bin = os.path.join(self.lp_home, "bin")

    def __call__(self, argv, rel=None, manifest_url=None, timeout=60, **env):
        e = run.lpc_env(self.home, **env)
        url = manifest_url or (rel.manifest_url if rel else None)
        if url:
            e["LPC_MANIFEST_URL"] = url
        t = time.monotonic()
        try:
            p = run.run_lpc(argv, e, cwd=self.home, timeout=timeout)
            rc, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as x:
            rc, out, err = None, x.stdout or "", x.stderr or ""
            out = out.decode() if isinstance(out, bytes) else out
            err = err.decode() if isinstance(err, bytes) else err
        return {"argv": argv, "rc": rc, "out": out, "err": err, "text": out + "\n" + err, "s": time.monotonic() - t,
                "json": parse_json(out) or parse_json(err)}

    # ---- the cache as it is on disk
    def current(self):
        try:
            with open(os.path.join(self.bin, "current.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def path(self, ver, name="lpws"):
        return os.path.join(self.bin, ver, exe(name))

    def files(self):
        out = []
        for d, _dirs, fs in os.walk(self.bin):
            for f in fs:
                out.append(os.path.relpath(os.path.join(d, f), self.bin).replace(os.sep, "/"))
        return sorted(out)

    def executables(self):
        if IS_WIN:
            return sorted(f for f in self.files() if f.endswith(".exe"))
        return sorted(f for f in self.files() if os.access(os.path.join(self.bin, f), os.X_OK))


def key(name="lpws"):
    """<name>-<os>-<arch> of this computer, as lpc computes it (the lpc under test's own code)."""
    r = subprocess.run([run.python(), "-c", "from lp.lpc import binaries as b; print(b.key(%r))" % name],
                       env=dict(os.environ, PYTHONPATH=run.pythonpath()), capture_output=True, text=True, timeout=60,
                       cwd=tempfile.gettempdir())
    if r.returncode != 0:
        raise unittest.SkipTest("cannot import lp.lpc.binaries: " + r.stderr.strip()[-200:])
    return r.stdout.strip()


class Base(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.key = key()

    def ok(self, r):
        self.assertEqual(r["rc"], 0, r["text"])

    def failed(self, r):
        self.assertIsNotNone(r["rc"], "still running after %.1fs: %s" % (r["s"], r["text"]))
        self.assertNotEqual(r["rc"], 0, r["text"])

    def installed_good(self, lpc, rel, ver):
        """The good binary of `ver` is installed and current."""
        p = lpc.path(ver)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), rel.blob("lpws"), "the installed lpws is not the served one")
        if not IS_WIN:
            self.assertTrue(os.access(p, os.X_OK), "lpws is not executable")
        cur = lpc.current()
        self.assertEqual(cur["version"], ver, cur)
        self.assertEqual(cur["files"][self.key], {"path": p, "sha256": rel.sha256("lpws"), "size": len(rel.blob("lpws"))})

    def nothing_new(self, lpc, before_exec, ver_kept, ver_refused):
        """After a refused update: nothing of ver_refused installed, nothing new executable, ver_kept still current."""
        self.assertFalse(os.path.exists(lpc.path(ver_refused)), lpc.files())
        self.assertEqual(lpc.executables(), before_exec, "a partial or refused binary was left executable: %s" % lpc.files())
        parts = [f for f in lpc.files() if ".part" in f]
        for f in parts:
            self.assertNotIn(f, lpc.executables())
        cur = lpc.current()
        if ver_kept:
            self.assertEqual(cur["version"], ver_kept, "a refused update changed current.json: %s" % cur)
        else:
            self.assertFalse(cur and cur.get("files"), "a refused update recorded a file: %s" % cur)

    def plain_network(self, r):
        self.assertEqual(r["rc"], EXIT["network"], r["text"])
        j = r["json"] or {}
        if isinstance(j.get("error"), dict):
            self.assertEqual(j["error"]["code"], "network", j)
        self.assertRegex(r["text"], OFFLINE_RE)
        self.assertNotRegex(r["text"], RAW_ERR_RE)

    def preinstalled(self):
        """A home with the good lpws V1 installed through lpc update."""
        lpc = Lpc()
        with FakeRelease("good", version=V1) as rel:
            r = lpc(["update", "--version", V1, "--json"], rel)
        self.ok(r)
        return lpc


# ------------------------------------------------------------------ good path
@run.skip_unless_lpc("cmd_update")
class UpdateGood(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.lpc = Lpc()
        with FakeRelease("good", version=V1) as rel:
            cls.rel = rel
            cls.r = cls.lpc(["update", "--version", V1, "--json"], rel)
            cls.reqs = list(rel.requests)

    def test_exit_and_json(self):
        self.ok(self.r)
        j = json.loads(self.r["out"])
        self.assertIs(j.get("ok"), True, j)
        self.assertEqual(j["version"], V1)
        self.assertEqual(j["files"], [{"name": "lpws", "path": self.lpc.path(V1)}])

    def test_cache_layout(self):
        self.installed_good(self.lpc, self.rel, V1)
        self.assertEqual(self.lpc.current()["manifest"], self.rel.manifest_url)
        self.assertEqual(self.lpc.files(), sorted(["current.json", V1 + "/" + exe("lpws")]))
        self.assertEqual(self.lpc.executables(), [V1 + "/" + exe("lpws")])

    def test_requests(self):
        paths = [q["path"] for q in self.reqs]
        self.assertEqual(paths, ["/manifest.json", "/files/" + self.key], self.reqs)
        self.assertTrue(all(q["status"] == 200 for q in self.reqs), self.reqs)

    def test_version_json(self):
        r = self.lpc(["version", "--json"])
        self.ok(r)
        self.assertEqual(json.loads(r["out"])["binaries"], V1, r["text"])

    def test_doctor_sees_it(self):
        r = self.lpc(["doctor", "--json"])
        self.ok(r)
        rows = {c["name"]: c for c in json.loads(r["out"])["checks"] if c["group"] == "binaries"}
        self.assertTrue(rows["lpws"]["ok"], rows)
        self.assertEqual(rows["lpws"]["detail"], self.lpc.path(V1))
        self.assertTrue(rows["version"]["detail"].startswith(V1), rows)

    @unittest.skipIf(IS_WIN, "the fake binary is a POSIX shell script")
    def test_binary_runs(self):
        p = subprocess.run([self.lpc.path(V1)], capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "lpws " + V1))

    def test_second_update_moves_current_and_keeps_names(self):
        lpc = Lpc()
        with FakeRelease("good", version=V1) as rel:
            self.ok(lpc(["update", "--version", V1], rel))
        with FakeRelease("good", version=V2) as rel2:
            r = lpc(["update", "--version", V2], rel2)
            self.ok(r)
            self.assertIn("lpws %s: %s" % (V2, lpc.path(V2)), r["out"])
            self.installed_good(lpc, rel2, V2)
        self.assertEqual(json.loads(lpc(["version", "--json"])["out"])["binaries"], V2)
        self.assertEqual(lpc.executables(), sorted([V1 + "/" + exe("lpws"), V2 + "/" + exe("lpws")]))

    def test_update_refetches_a_changed_binary(self):
        """A binary changed on disk after install: doctor says so, lpc update puts the good one back."""
        lpc = Lpc()
        with FakeRelease("good", version=V1) as rel:
            self.ok(lpc(["update", "--version", V1], rel))
            with open(lpc.path(V1), "r+b") as f:
                f.seek(10)
                f.write(b"Z")
            rows = {c["name"]: c for c in json.loads(lpc(["doctor", "--json"])["out"])["checks"] if c["group"] == "binaries"}
            self.assertFalse(rows["lpws"]["ok"], rows)
            self.assertIn("sha256", rows["lpws"]["detail"])
            self.ok(lpc(["update", "--version", V1], rel))
            self.installed_good(lpc, rel, V1)

    def test_bad_option_is_usage(self):
        r = self.lpc(["update", "--bogus"])
        self.assertEqual(r["rc"], EXIT["usage"], r["text"])


# ------------------------------------------------------------------ refusals: tampered, truncated, 404, wrong version
@run.skip_unless_lpc("cmd_update")
class UpdateRefusals(Base):
    def refused(self, mode, **kw):
        lpc = self.preinstalled()
        before = lpc.executables()
        with FakeRelease(mode, version=V2, **kw) as rel:
            r = lpc(["update", "--version", V2, "--json"], rel)
        return lpc, before, r

    def test_tampered_sha_refused(self):
        lpc, before, r = self.refused("tampered")
        self.assertEqual(r["rc"], EXIT["error"], r["text"])
        self.assertIs(r["json"]["ok"], False)
        self.assertEqual(r["json"]["error"]["code"], "error")
        self.assertIn("sha256", r["json"]["error"]["message"])
        self.assertEqual(r["json"]["exit_code"], 1)
        self.nothing_new(lpc, before, V1, V2)
        v = lpc(["version", "--json"])
        self.assertEqual(json.loads(v["out"])["binaries"], V1)

    def test_tampered_human_text(self):
        lpc = Lpc()
        with FakeRelease("tampered", version=V1) as rel:
            r = lpc(["update", "--version", V1], rel)
        self.assertEqual(r["rc"], EXIT["error"], r["text"])
        self.assertIn("sha256", r["err"])
        self.assertIn("nothing installed", r["err"])
        self.nothing_new(lpc, [], None, V1)

    def test_truncated_refused(self):
        lpc, before, r = self.refused("truncated")
        self.assertEqual(r["rc"], EXIT["error"], r["text"])
        self.assertRegex(r["json"]["error"]["message"], r"bytes.*manifest says")
        self.nothing_new(lpc, before, V1, V2)

    def test_manifest_404_fails_clean(self):
        lpc, before, r = self.refused("404")
        self.failed(r)
        self.nothing_new(lpc, before, V1, V2)

    @gap("UPD-04")
    def test_manifest_404_words_and_exit(self):
        lpc, before, r = self.refused("404")
        self.assertIn(r["rc"], (EXIT["not_found"], EXIT["network"]), r["text"])
        self.assertNotRegex(r["text"], RAW_ERR_RE)

    def test_file_404_fails_clean(self):
        lpc, before, r = self.refused("404_file")
        self.failed(r)
        self.nothing_new(lpc, before, V1, V2)

    @gap("UPD-04")
    def test_file_404_words(self):
        lpc, before, r = self.refused("404_file")
        self.assertIn(r["rc"], (EXIT["not_found"], EXIT["network"]), r["text"])
        self.assertNotRegex(r["text"], RAW_ERR_RE)

    @gap("UPD-05")
    def test_wrong_version_manifest_refused(self):
        lpc = Lpc()
        with FakeRelease("good", version=V1, manifest_version="9.9.8") as rel:
            r = lpc(["update", "--version", V1, "--json"], rel)
        self.assertEqual(r["rc"], EXIT["error"], r["text"])
        self.assertIn("9.9.8", r["text"])
        self.nothing_new(lpc, [], None, "9.9.8")


# ------------------------------------------------------------------ network: closed server, cut, resume, slow
@run.skip_unless_lpc("cmd_update")
class UpdateNetwork(Base):
    def test_closed_server_fails_clean(self):
        lpc = self.preinstalled()
        before = lpc.executables()
        r = lpc(["update", "--version", V2, "--json"], manifest_url="http://127.0.0.1:%d/manifest.json" % run.closed_port())
        self.failed(r)
        self.assertIs(r["json"]["ok"], False, r["text"])
        self.nothing_new(lpc, before, V1, V2)

    @gap("OFF-03")
    def test_closed_server_exit_12(self):
        lpc = Lpc()
        r = lpc(["update", "--version", V2, "--json"], manifest_url="http://127.0.0.1:%d/manifest.json" % run.closed_port())
        self.assertEqual(r["rc"], EXIT["network"], r["text"])
        self.assertEqual(r["json"]["error"]["code"], "network")

    @gap("OFF-01")
    def test_closed_server_plain_words(self):
        lpc = Lpc()
        r = lpc(["update", "--version", V2], manifest_url="http://127.0.0.1:%d/manifest.json" % run.closed_port())
        self.assertRegex(r["text"], OFFLINE_RE)
        self.assertNotRegex(r["text"], RAW_ERR_RE)

    def cut_run(self):
        """Every file request is cut: the run fails; returns (lpc, rel still running, r, executables before)."""
        lpc = self.preinstalled()
        before = lpc.executables()
        rel = FakeRelease("resume", version=V2, cuts=100).start()
        self.addCleanup(rel.stop)
        r = lpc(["update", "--version", V2, "--json"], rel)
        return lpc, rel, r, before

    def test_cut_download_fails_clean(self):
        lpc, rel, r, before = self.cut_run()
        self.failed(r)
        self.assertTrue(rel.file_requests(), rel.requests)
        self.assertTrue(all(q["sent"] < rel.size for q in rel.file_requests()), rel.requests)
        self.nothing_new(lpc, before, V1, V2)

    @gap("UPD-01")
    def test_cut_download_network_words(self):
        lpc, rel, r, before = self.cut_run()
        self.plain_network(r)

    def test_next_run_after_cut_installs(self):
        lpc, rel, r, before = self.cut_run()
        self.failed(r)
        rel.set_mode("good")
        r2 = lpc(["update", "--version", V2, "--json"], rel)
        self.ok(r2)
        self.installed_good(lpc, rel, V2)
        self.assertEqual([f for f in lpc.files() if ".part" in f], [], lpc.files())

    @gap("UPD-02")
    def test_next_run_resumes_with_range(self):
        lpc, rel, r, before = self.cut_run()
        self.failed(r)
        got = sum(q["sent"] for q in rel.file_requests())
        self.assertTrue([f for f in lpc.files() if f.endswith(".part")], "no part file kept to resume: %s" % lpc.files())
        rel.set_mode("good")
        n = len(rel.requests)
        self.ok(lpc(["update", "--version", V2, "--json"], rel))
        last = [q for q in rel.requests[n:] if q["path"].startswith("/files/")]
        self.assertEqual(len(last), 1, last)
        self.assertRegex(last[0]["range"] or "", r"^bytes=[1-9]\d*-$", last)
        self.assertEqual(last[0]["status"], 206)
        self.assertEqual(last[0]["sent"], rel.size - int(last[0]["range"][6:-1]))
        self.assertLessEqual(int(last[0]["range"][6:-1]), got)
        self.installed_good(lpc, rel, V2)

    @gap("UPD-02")
    def test_one_cut_is_resumed_in_the_same_run(self):
        lpc = Lpc()
        with FakeRelease("resume", version=V1, cuts=1) as rel:
            r = lpc(["update", "--version", V1, "--json"], rel)
            reqs = rel.file_requests()
        self.ok(r)
        self.assertGreaterEqual(len(reqs), 2, reqs)
        self.assertRegex(reqs[1]["range"] or "", r"^bytes=[1-9]\d*-$", reqs)
        self.installed_good(lpc, rel, V1)

    def test_slow_first_byte_still_installs(self):
        lpc = Lpc()
        with FakeRelease("slow", version=V1, slow_s=2.0) as rel:
            r = lpc(["update", "--version", V1, "--json"], rel)
        self.ok(r)
        self.assertGreaterEqual(r["s"], 2.0, "the slow server did not slow the run")
        self.installed_good(lpc, rel, V1)

    def test_slow_manifest_still_installs(self):
        lpc = Lpc()
        with FakeRelease("slow_manifest", version=V1, slow_s=2.0) as rel:
            r = lpc(["update", "--version", V1], rel)
        self.ok(r)
        self.installed_good(lpc, rel, V1)

    @gap("UPD-03")
    def test_silent_server_given_up_in_time(self):
        lpc = self.preinstalled()
        before = lpc.executables()
        with FakeRelease("slow", version=V2, slow_s=25.0) as rel:
            r = lpc(["update", "--version", V2, "--json"], rel, timeout=40, LPC_NET_FIRST_S="2", LPC_NET_CONNECT_S="2")
        self.assertLessEqual(r["s"], 15.0, "still waiting after %.1fs" % r["s"])
        self.plain_network(r)
        self.nothing_new(lpc, before, V1, V2)


# ------------------------------------------------------------------ lpc doctor --fetch (the installers call it)
@run.skip_unless_lpc("cmd_doctor")
class DoctorFetch(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        r = subprocess.run([run.python(), "-c", "from lp.lpc import binaries as b; print(b.BIN_VERSION)"],
                           env=dict(os.environ, PYTHONPATH=run.pythonpath()), capture_output=True, text=True, timeout=60,
                           cwd=tempfile.gettempdir())
        cls.pin = r.stdout.strip() or V1
        probe = Lpc()(["doctor", "--fetch", "--json"], manifest_url="http://127.0.0.1:%d/m.json" % run.closed_port())
        if probe["rc"] == EXIT["usage"]:
            raise unittest.SkipTest("this lpc has no doctor --fetch")

    def test_fetch_installs_and_reports(self):
        lpc = Lpc()
        with FakeRelease("good", version=self.pin) as rel:
            r = lpc(["doctor", "--fetch", "--json"], rel)
        self.ok(r)
        rows = {c["name"]: c for c in json.loads(r["out"])["checks"] if c["group"] == "binaries"}
        self.assertTrue(rows["lpws"]["ok"], rows)
        self.installed_good(lpc, rel, self.pin)

    def test_fetch_tampered_fails_clean(self):
        lpc = Lpc()
        with FakeRelease("tampered", version=self.pin) as rel:
            r = lpc(["doctor", "--fetch", "--json"], rel)
        self.failed(r)
        self.assertIn("sha256", r["text"])
        self.nothing_new(lpc, [], None, self.pin)

    @gap("UPD-06")
    def test_fetch_tampered_is_not_network(self):
        lpc = Lpc()
        with FakeRelease("tampered", version=self.pin) as rel:
            r = lpc(["doctor", "--fetch", "--json"], rel)
        self.assertEqual(r["rc"], EXIT["error"], r["text"])

    def test_fetch_closed_server_exit_12(self):
        lpc = Lpc()
        r = lpc(["doctor", "--fetch", "--json"], manifest_url="http://127.0.0.1:%d/manifest.json" % run.closed_port())
        self.assertEqual(r["rc"], EXIT["network"], r["text"])
        self.assertEqual(r["json"]["error"]["code"], "network")
        self.nothing_new(lpc, [], None, self.pin)

    @gap("OFF-01")
    def test_fetch_closed_server_plain_words(self):
        lpc = Lpc()
        r = lpc(["doctor", "--fetch"], manifest_url="http://127.0.0.1:%d/manifest.json" % run.closed_port())
        self.assertRegex(r["text"], OFFLINE_RE)
        self.assertNotRegex(r["text"], RAW_ERR_RE)


class GapRegister(unittest.TestCase):
    def test_every_gap_is_used_and_owned(self):
        used = set()
        for obj in list(globals().values()):
            if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                for n in dir(obj):
                    g = getattr(getattr(obj, n), "gap_id", None)
                    if g:
                        used.add(g)
        self.assertEqual(used, set(GAPS))
        for g in GAPS.values():
            self.assertIn(g["owner"], ("M0", "M7", "M14a", "M14b"))
            self.assertIn(g["fixed_by"], ("netfetch", None))


if __name__ == "__main__":
    unittest.main()
