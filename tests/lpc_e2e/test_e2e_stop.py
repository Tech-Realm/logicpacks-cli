"""End to end: `lpc stop` and the server lifecycle, with the hub, the coding workspace and Creative Studio running at once.

Every case runs the real lpc command in a child process in its own HOME + LP_HOME (test_e2e_hub_code.World: no keys, the
LogicPacks API on a closed port, --no-open). The servers are tests/fakes/fake_lpws.py (code + the per-user hub) and
tests/fakes/fake_m70.py (Creative Studio), or real binaries: LPC_E2E_LPWS=/path/lpws, LPC_TEST_M70=/path/m70.

What it proves: lpc stop DIR / --all / --all --kind K stop what they say and nothing else; every stopped server's process
group is empty afterwards (ps, no psutil); ports close; registry files and start locks go; a stale registry file or start
lock of a dead pid is dropped; a pid that was reused by an unrelated process is never signalled; a second profile
(another HOME / LP_HOME) is never touched; --json prints one object with the documented shape and exit codes.

Known product gaps are marked with _gap(...): an expected failure while the fix is missing (and only when the failing
assertion is the gap itself; any other failure stays red), a plain test once the probe sees the fix, so merging it turns
them into real checks, not red. Strict ones (no fix on any branch yet) fail loudly once fixed: drop the marker then. Findings for M0 (cmd_stop.py, registry.py, servers.py are M0's files; none changed here).
Windows paths are covered by tests/test_lpc_windows_paths.py and tests/win/; the process-group checks are POSIX.

    python3 -m unittest tests.lpc_e2e.test_e2e_stop -v        # from the repo root
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from . import run as R
    from .test_e2e_hub_code import World, _alive, _port, _port_open, _wait_closed, _wait_dead, _dead_pid, EXIT
except ImportError:                       # run as a plain file / from tests/lpc_e2e
    sys.path.insert(0, HERE)
    import run as R
    from test_e2e_hub_code import World, _alive, _port, _port_open, _wait_closed, _wait_dead, _dead_pid, EXIT

IS_WIN = sys.platform.startswith("win")
FAKE_M70 = os.path.join(os.path.dirname(HERE), "fakes", "fake_m70.py")
REAL_LPWS = os.environ.get("LPC_E2E_LPWS") or ""
REAL_M70 = os.environ.get("LPC_TEST_M70") or ""
STOPPED_KEYS = {"kind", "folder", "pid", "port"}


# ---------- which fixes are in the lp under test (the repo's own lp.lpc) ----------

def _probe(mod, attr):
    try:
        sys.path.insert(0, R.REPO)
        m = __import__("lp.lpc." + mod, fromlist=[attr])
        return hasattr(m, attr)
    except Exception:
        return False
    finally:
        try:
            sys.path.remove(R.REPO)
        except ValueError:
            pass


# lpc/wf-win-stop-creative: lpc stop knows every kind (creative, jupyter, mail, spaces), --kind hub needs --all
STOP_EVERY_KIND = _probe("servers", "STOP_KINDS")
# lpc/wf-win-stop-creative + wf-hub-lock-lphome: the hub of *this* profile only (LP_HOME/hub when LP_HOME is set)
HUB_PER_PROFILE = _probe("paths", "hub_dirs")


def _not_expecting(case):
    oc = getattr(case, "_outcome", None)
    if oc is not None and hasattr(oc, "expecting_failure"):
        oc.expecting_failure = False


def _gap(fixed, why, match):
    """A known gap (`why` says whose). While `fixed` is False the case must fail, and with an assertion whose text holds
    `match` (any other failure, or a crash, stays a real failure): then it counts as an expected failure. If it passes
    while not marked fixed, it fails and says to drop the marker. Once `fixed` is True it is a plain test."""
    def deco(fn):
        if fixed:
            return fn

        def wrapper(self, *a, **k):
            # unittest reads __unittest_expecting_failure__ before the call; a failure that is not the gap (and a pass)
            # switches its outcome back to "not expecting", so those are reported as real failures
            try:
                fn(self, *a, **k)
            except AssertionError as e:
                if match not in str(e):
                    _not_expecting(self)
                raise
            except BaseException as e:
                if not isinstance(e, unittest.SkipTest):
                    _not_expecting(self)
                raise
            _not_expecting(self)
            self.fail("this gap looks fixed (%s): drop its _gap marker" % why)
        wrapper.__name__ = fn.__name__
        wrapper.__unittest_expecting_failure__ = True
        wrapper.__doc__ = "GAP: %s\n%s" % (why, fn.__doc__ or "")
        return wrapper
    return deco


# ---------- processes (POSIX: ps, no psutil) ----------

def _group(pgid):
    """Pids of live processes in process group `pgid` (lpc starts every server in its own session, so pgid == its pid).
    Zombies don't count: they have ended and wait for their parent."""
    r = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, timeout=10)
    out = []
    for line in r.stdout.splitlines():
        w = line.split()
        if len(w) >= 3 and w[0].isdigit() and w[1].isdigit() and int(w[1]) == int(pgid) and not w[2].startswith("Z"):
            out.append(int(w[0]))
    return out


def _wait_group_empty(pgid, limit=5.0):
    t0 = time.time()
    while _group(pgid) and time.time() - t0 < limit:
        time.sleep(0.05)
    return _group(pgid)


def _sleeper():
    """An unrelated process of ours that listens on nothing (what a reused pid looks like to lpc)."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _closed_port():
    return R.closed_port()


# ---------- the world: code + hub (World) + Creative Studio ----------

def _m70_wrapper(bindir):
    if REAL_M70:
        return os.path.abspath(REAL_M70)
    p = os.path.join(bindir, "m70")
    with open(p, "w") as f:
        f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, FAKE_M70))
    os.chmod(p, 0o755)
    return p


@unittest.skipIf(IS_WIN, "POSIX process groups; Windows stop paths: tests/test_lpc_windows_paths.py, tests/win/")
@R.skip_unless_lpc("cmd_stop", "run")
class StopLifecycle(unittest.TestCase):
    backend = "real" if REAL_LPWS else "fake"

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lpc-e2e-stop-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)       # runs last
        self.pids = []                                       # every server pid this case saw: ours, killed at the end
        self.addCleanup(self._kill_ours)
        self.w = self.world("a")

    def world(self, name, home=None):
        t = os.path.join(self.tmp, name)
        os.makedirs(t)
        w = World(t, self.backend)
        w.env["LPC_M70"] = _m70_wrapper(w.bindir)
        w.env.pop("FAKE_M70_CHILD", None)
        if home:                                             # same HOME as another world, own LP_HOME (a second profile)
            w.env.update(HOME=home, USERPROFILE=home)
        self.addCleanup(w.cleanup)
        return w

    def sleeper(self):
        p = _sleeper()
        self.addCleanup(lambda: (p.kill(), p.wait(10)))
        return p

    def _kill_ours(self):
        for pid in self.pids:
            if _alive(pid):
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass

    # ----- starting things -----

    def code(self, w, folder):
        d, _ = w.json("code", folder, "--no-open")
        self.assertEqual(d["kind"], "code")
        self.pids.append(d["pid"])
        return d

    def hub(self, w, folder):
        d, _ = w.json(folder, "--no-open")
        if d["kind"] != "hub":
            self.skipTest("this lpws has no hub (lpc . opened %s)" % d["kind"])
        self.pids.append(d["pid"])
        return dict(d, port=_port(d))

    def creative(self, w, folder, **env):
        d, _ = w.json("creative", folder, "--no-open", env=env, timeout=90)
        self.assertIs(d["ok"], True, d)
        self.pids.append(d["pid"])
        self.assertEqual(self._health(d["port"]), d["pid"])
        return d

    def creative_run_dir(self, w, folder):
        sys.path.insert(0, R.REPO)
        try:
            from lp.lpc.cmd_creative import folder_id
        finally:
            sys.path.remove(R.REPO)
        return os.path.join(w.home, "creative", folder_id(os.path.realpath(folder)))

    @staticmethod
    def _health(port):
        import urllib.request
        try:
            o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with o.open("http://127.0.0.1:%d/api/health" % int(port), timeout=2) as r:
                return json.loads(r.read()).get("pid")
        except Exception:
            return None

    def everything(self, w, folder):
        """hub + code + creative for `folder`: {kind: result}."""
        return {"hub": self.hub(w, folder), "code": self.code(w, folder), "creative": self.creative(w, folder)}

    # ----- checks -----

    def assert_stop_json(self, d):
        self.assertIs(d["ok"], True, d)
        self.assertEqual(d["exit_code"], 0, d)
        self.assertIsInstance(d["stopped"], list, d)
        for e in d["stopped"]:
            self.assertEqual(set(e), STOPPED_KEYS, e)
            self.assertIsInstance(e["pid"], int, e)
            self.assertIsInstance(e["port"], int, e)
            self.assertTrue(os.path.isabs(e["folder"]), e)
        return sorted((e["kind"], e["pid"]) for e in d["stopped"])

    def assert_gone(self, s):
        """Process, its whole process group and its port: all gone."""
        self.assertTrue(_wait_dead(s["pid"]), "pid %s still runs" % s["pid"])
        self.assertEqual(_wait_group_empty(s["pid"]), [], "processes left in the group of %s" % s["pid"])
        self.assertTrue(_wait_closed(s["port"]), "port %s still open" % s["port"])

    def assert_running(self, s):
        self.assertTrue(_alive(s["pid"]), "pid %s was stopped" % s["pid"])
        self.assertTrue(_port_open(s["port"]), "port %s was closed" % s["port"])

    def assert_no_state(self, w):
        self.assertEqual(w.entries(), [], "registry files left")
        self.assertEqual(w.files(".lock"), [], "start locks left")

    # ================================================================ lpc stop DIR

    def test_stop_dir_stops_that_folders_code_only_leaves_hub_and_other_folder(self):
        w = self.w
        other = os.path.join(w.tmp, "other folder")
        os.makedirs(other)
        h, a, b = self.hub(w, w.proj), self.code(w, w.proj), self.code(w, other)
        d, _ = w.json("stop", w.proj)
        self.assertEqual(self.assert_stop_json(d), [("code", a["pid"])])
        self.assertEqual(d["stopped"][0]["folder"], os.path.realpath(w.proj))
        self.assertEqual(d["stopped"][0]["port"], a["port"])
        self.assert_gone(a)
        self.assert_running(h)                               # the hub is per user: lpc stop DIR leaves it
        self.assert_running(b)
        self.assertEqual([e["pid"] for e in w.entries()], [b["pid"]])
        r, _ = w.run("stop", cwd=other)                      # no DIR = this folder
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(("stopped code %s (pid %d, port %d)" % (os.path.realpath(other), b["pid"], b["port"])).encode(), r.stdout)
        self.assert_gone(b)
        self.assert_running(h)
        self.assert_no_state(w)
        r, _ = w.run("stop", w.proj)                         # again: nothing, exit 0, says so
        self.assertEqual((r.returncode, r.stdout.strip()), (0, ("nothing running for %s" % w.proj).encode()))

    def test_stop_dir_leaves_creative_running_when_not_asked(self):
        """`lpc stop DIR --kind code` leaves that folder's Creative Studio alone (and it keeps answering)."""
        w = self.w
        c, a = self.creative(w, w.proj), self.code(w, w.proj)
        d, _ = w.json("stop", w.proj, "--kind", "code")
        self.assertEqual(self.assert_stop_json(d), [("code", a["pid"])])
        self.assert_gone(a)
        self.assert_running(c)
        self.assertEqual(self._health(c["port"]), c["pid"])

    @_gap(STOP_EVERY_KIND, "M0: lpc stop DIR does not stop the folder's Creative Studio (m70 keeps its own state in "
                           "LP_HOME/creative/<id>/server.json, not lpc's registry); fixed on lpc/wf-win-stop-creative",
          "creative not stopped by stop DIR")
    def test_stop_dir_stops_creative_too(self):
        w = self.w
        c, a = self.creative(w, w.proj), self.code(w, w.proj)
        d, _ = w.json("stop", w.proj)
        self.assertEqual(self.assert_stop_json(d), sorted([("code", a["pid"]), ("creative", c["pid"])]),
                         "creative not stopped by stop DIR")
        self.assert_gone(a)
        self.assert_gone(c)

    # ================================================================ lpc stop --all

    def test_stop_all_stops_hub_and_every_code_server_and_their_groups(self):
        w = self.w
        other = os.path.join(w.tmp, "other folder")
        os.makedirs(other)
        h, a, b = self.hub(w, w.proj), self.code(w, w.proj), self.code(w, other)
        d, _ = w.json("stop", "--all", cwd=other)
        self.assertEqual(self.assert_stop_json(d), sorted([("hub", h["pid"]), ("code", a["pid"]), ("code", b["pid"])]))
        for s in (h, a, b):
            self.assert_gone(s)
        self.assertIsNone(w.hub(), "hub.json left")
        self.assert_no_state(w)
        d, _ = w.json("stop", "--all")
        self.assertEqual(d["stopped"], [])
        r, _ = w.run("stop", "--all")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"nothing running"))

    @_gap(STOP_EVERY_KIND, "M0: lpc stop --all leaves Creative Studio running (wine-smoke finding; fixed on "
                           "lpc/wf-win-stop-creative)", "creative not stopped by stop --all")
    def test_stop_all_stops_creative_too(self):
        w = self.w
        s = self.everything(w, w.proj)
        d, _ = w.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), sorted((k, v["pid"]) for k, v in s.items()),
                         "creative not stopped by stop --all")
        for v in s.values():
            self.assert_gone(v)
        r = w.json("creative", w.proj, "--status")[0]
        self.assertIs(r["running"], False)

    def test_stop_all_kind_code_leaves_hub_and_creative(self):
        w = self.w
        s = self.everything(w, w.proj)
        d, _ = w.json("stop", "--all", "--kind", "code")
        self.assertEqual(self.assert_stop_json(d), [("code", s["code"]["pid"])])
        self.assert_gone(s["code"])
        self.assert_running(s["hub"])
        self.assert_running(s["creative"])
        again, _ = w.json(w.proj, "--no-open")               # the hub is the same one, reused
        self.assertEqual((again["reused"], again["pid"]), (True, s["hub"]["pid"]))

    def test_stop_all_kind_hub_leaves_code_and_creative(self):
        w = self.w
        s = self.everything(w, w.proj)
        d, _ = w.json("stop", "--all", "--kind", "hub")
        self.assertEqual(self.assert_stop_json(d), [("hub", s["hub"]["pid"])])
        self.assertEqual(d["stopped"][0]["port"], s["hub"]["port"])
        self.assert_gone(s["hub"])
        self.assertIsNone(w.hub())
        self.assert_running(s["code"])
        self.assert_running(s["creative"])
        b, _ = w.json("code", w.proj, "--no-open")           # lpc code . still reuses its server
        self.assertEqual((b["reused"], b["pid"]), (True, s["code"]["pid"]))

    @_gap(STOP_EVERY_KIND, "M0: lpc stop --all --kind creative finds nothing (creative is not in lpc's registry); fixed "
                           "on lpc/wf-win-stop-creative", "stop --all --kind creative stopped")
    def test_stop_all_kind_creative_stops_only_creative(self):
        w = self.w
        s = self.everything(w, w.proj)
        d, _ = w.json("stop", "--all", "--kind", "creative")
        self.assertEqual(self.assert_stop_json(d), [("creative", s["creative"]["pid"])],
                         "stop --all --kind creative stopped")
        self.assert_gone(s["creative"])
        self.assert_running(s["hub"])
        self.assert_running(s["code"])

    @_gap(STOP_EVERY_KIND, "M0: --kind hub without --all exits 0 with nothing stopped instead of a usage error (the hub "
                           "is one per user); an unknown --kind is accepted silently; fixed on lpc/wf-win-stop-creative", "exit 0 (want 2)")
    def test_kind_hub_without_all_and_unknown_kind_are_usage_errors(self):
        w = self.w
        h = self.hub(w, w.proj)
        for args in (["stop", w.proj, "--kind", "hub"], ["stop", "--all", "--kind", "nonsense"]):
            d, _ = w.json(*args, rc=EXIT["usage"])
            self.assertEqual((d["ok"], d["error"]["code"], d["exit_code"]), (False, "usage", 2), d)
        self.assert_running(h)

    # ================================================================ creative's own stop and its children

    def test_creative_stop_then_lpc_stop_all_is_clean(self):
        w = self.w
        c, a = self.creative(w, w.proj), self.code(w, w.proj)
        d, _ = w.json("creative", w.proj, "--stop")
        self.assertEqual((d["stopped"], d["pid"]), (True, c["pid"]))
        self.assert_gone(c)
        self.assertFalse(os.path.exists(os.path.join(self.creative_run_dir(w, w.proj), "server.json")))
        d, _ = w.json("creative", w.proj, "--stop")          # not running: fine, says so
        self.assertEqual((d["stopped"], d["was_running"]), (False, False))
        d, _ = w.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [("code", a["pid"])])
        self.assert_gone(a)
        self.assert_no_state(w)

    @unittest.skipIf(REAL_M70, "the helper child is the fake m70's switch")
    @_gap(False, "M4 cmd_creative.stop / M0 registry.kill_tree: stopping Creative Studio signals the m70 pid only; a child "
                 "it started (ffmpeg trimming a clip) keeps running in its process group. Fix: os.killpg (lpc starts m70 "
                 "with start_new_session, so pgid == pid)", "m70's child outlived it")
    def test_creative_stop_ends_m70s_children(self):
        w = self.w
        c = self.creative(w, w.proj, FAKE_M70_CHILD="1")
        with open(os.path.join(self.creative_run_dir(w, w.proj), "child.pid")) as f:
            child = int(f.read())
        self.pids.append(child)
        self.assertIn(child, _group(c["pid"]))
        d, _ = w.json("creative", w.proj, "--stop")
        self.assertIs(d["stopped"], True)
        self.assertTrue(_wait_dead(c["pid"]))
        self.assertEqual(_wait_group_empty(c["pid"], 3), [], "m70's child outlived it")

    # ================================================================ stale state

    def test_stale_registry_file_and_start_lock_of_dead_pids(self):
        w = self.w
        a = self.code(w, w.proj)
        os.kill(a["pid"], signal.SIGKILL)                    # a crashed server: its registry file stays
        self.assertTrue(_wait_dead(a["pid"]) and _wait_closed(a["port"]))
        lock = w.lock_path(w.proj, "code")
        with open(lock, "w") as f:
            f.write(str(_dead_pid()))                        # and an lpc that died while starting one
        self.assertEqual(len(w.entries()), 1)
        d, _ = w.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [], "a dead server is not reported as stopped")
        self.assertEqual(w.entries(), [], "the stale registry file is dropped")
        b, wall = w.json("code", w.proj, "--no-open")        # the dead lpc's lock does not block the next start
        self.pids.append(b["pid"])
        self.assertIs(b["reused"], False)
        self.assertNotEqual(b["pid"], a["pid"])
        self.assertFalse(os.path.exists(lock))
        self.assertLess(wall, 10)
        d, _ = w.json("stop", w.proj)
        self.assertEqual(self.assert_stop_json(d), [("code", b["pid"])])
        self.assert_gone(b)
        self.assert_no_state(w)

    def test_stale_creative_and_hub_files_of_dead_pids(self):
        w = self.w
        c, h = self.creative(w, w.proj), self.hub(w, w.proj)
        os.kill(c["pid"], signal.SIGKILL)
        os.kill(h["pid"], signal.SIGKILL)
        self.assertTrue(_wait_dead(c["pid"]) and _wait_dead(h["pid"]))
        self.assertIsNotNone(w.hub(), "a killed hub leaves hub.json")
        d, _ = w.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [])
        st, _ = w.json("creative", w.proj, "--status")
        self.assertIs(st["running"], False)
        c2 = self.creative(w, w.proj)                        # and both start again
        self.assertIs(c2["reused"], False)
        h2 = self.hub(w, w.proj)
        self.assertIs(h2["reused"], False)

    # ================================================================ pid reuse

    def test_reused_pid_in_hub_and_creative_files_is_never_signalled(self):
        w = self.w
        p = self.sleeper()
        port = _closed_port()
        os.makedirs(os.path.join(w.home, "hub"), exist_ok=True)
        with open(os.path.join(w.home, "hub", "hub.json"), "w") as f:
            json.dump({"pid": p.pid, "port": port}, f)
        run = self.creative_run_dir(w, w.proj)
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "server.json"), "w") as f:
            json.dump({"pid": p.pid, "port": port, "url": "http://127.0.0.1:%d/" % port, "root": os.path.realpath(w.proj)}, f)
        d, _ = w.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [])
        d, _ = w.json("creative", w.proj, "--stop")
        self.assertIs(d["stopped"], False)
        time.sleep(0.2)
        self.assertIsNone(p.poll(), "lpc signalled an unrelated process whose pid was in a stale state file")

    @_gap(False, "M0 registry.stop_entry (servers.stop, servers.ensure): a registry file whose server died and whose pid "
                 "now belongs to an unrelated process: lpc stop sends that process SIGTERM, then SIGKILL, because it only "
                 "checks the pid is alive. Fix: signal only when the port still answers /healthz (or the process start "
                 "time matches `started`), else just drop the file", "killed an unrelated process")
    def test_reused_pid_in_registry_file_is_never_signalled(self):
        w = self.w
        a = self.code(w, w.proj)
        os.kill(a["pid"], signal.SIGKILL)
        self.assertTrue(_wait_dead(a["pid"]) and _wait_closed(a["port"]))
        p = self.sleeper()
        (e,) = [x for x in os.listdir(w.run_dir) if x.endswith(".json") and len(x) == 21]
        f = os.path.join(w.run_dir, e)
        with open(f) as fh:
            v = json.load(fh)
        v.update(pid=p.pid, port=_closed_port())
        with open(f, "w") as fh:
            json.dump(v, fh)
        d, _ = w.json("stop", w.proj)
        time.sleep(0.2)
        self.assertIsNone(p.poll(), "lpc stop DIR killed an unrelated process (reused pid)")
        self.assertEqual(self.assert_stop_json(d), [])
        self.assertEqual(w.entries(), [])

    # ================================================================ profiles

    def test_second_profile_is_never_touched(self):
        """Another HOME + LP_HOME on the same computer: its stop --all (and stop DIR on the same folder) touch nothing here."""
        a = self.w
        s = {"hub": self.hub(a, a.proj), "code": self.code(a, a.proj)}
        b = self.world("b")
        d, _ = b.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [])
        d, _ = b.json("stop", a.proj)
        self.assertEqual(self.assert_stop_json(d), [])
        for v in s.values():
            self.assert_running(v)
        self.assertEqual([e["pid"] for e in a.entries()], [s["code"]["pid"]])
        bc = self.code(b, a.proj)                            # the same folder in profile b: its own server
        self.assertNotEqual(bc["pid"], s["code"]["pid"])
        d, _ = b.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [("code", bc["pid"])])
        self.assert_gone(bc)
        for v in s.values():
            self.assert_running(v)

    def test_second_profile_leaves_creative_of_first(self):
        a = self.w
        c = self.creative(a, a.proj)
        b = self.world("b")
        d, _ = b.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [])
        d, _ = b.json("creative", a.proj, "--stop")
        self.assertIs(d["stopped"], False)
        self.assert_running(c)

    @_gap(HUB_PER_PROFILE, "M0/M3: with LP_HOME set, lpc stop --all still stops the HOME profile's hub (cmd_hub.hub_dir "
                           "ignores LP_HOME); fixed on lpc/wf-win-stop-creative + lpc/wf-hub-lock-lphome", "other profile's hub stopped")
    def test_profile_with_own_lp_home_but_same_home_leaves_the_hub(self):
        a = self.w
        h, code = self.hub(a, a.proj), self.code(a, a.proj)
        b = self.world("b", home=a.env["HOME"])
        d, _ = b.json("stop", "--all")
        self.assertEqual(self.assert_stop_json(d), [], "other profile's hub stopped")
        self.assert_running(h)
        self.assert_running(code)

    # ================================================================ --json and exit codes

    def test_json_one_line_and_exit_codes(self):
        w = self.w
        cases = [(["stop", "--bogus"], "usage"), (["stop", "--kind"], "usage"), (["stop", "--all", "--kind"], "usage")]
        for args, code in cases:
            r, _ = w.run(*(args + ["--json"]))
            d = w.parse(r, args, EXIT[code])
            self.assertEqual((d["ok"], d["exit_code"], d["error"]["code"]), (False, EXIT[code], code), (args, d))
            self.assertTrue(d["error"]["message"], d)
            self.assertEqual(r.stderr.strip(), b"", "--json errors go to stdout only: %r" % r.stderr)
            r, _ = w.run(*args)                              # human mode: same code, message on stderr
            self.assertEqual(r.returncode, EXIT[code], args)
            self.assertEqual(r.stdout, b"")
            self.assertIn(b"lpc", r.stderr)
        nope = os.path.join(w.tmp, "no such folder")
        d, _ = w.json("stop", nope)                          # nothing runs there: not an error
        self.assertEqual(self.assert_stop_json(d), [])
        a = self.code(w, w.proj)
        r, _ = w.run("stop", "--all", "--json")
        lines = r.stdout.decode().strip().splitlines()
        self.assertEqual((r.returncode, len(lines)), (0, 1), r.stdout)
        self.assertEqual(self.assert_stop_json(json.loads(lines[0])), [("code", a["pid"])])
        self.assert_gone(a)
        self.assertEqual(w.entries(), [], "no server left behind by any of these")


if __name__ == "__main__":
    unittest.main()
