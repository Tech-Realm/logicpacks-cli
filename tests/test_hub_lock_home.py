"""lp/lpc/cmd_hub.py: the hub start lock is released on every error path, and the hub's files live under LP_HOME.

Bugs (perf-cold-mac, 1 Jan): lpc read hub.json from $HOME/.logicpacks/hub while lpws hub writes it under $LP_HOME/hub, so with
LP_HOME set `lpc stop --all` left the hub running and a second `lpc .` did not see it; and a hub start that failed could leave
the start lock behind, so the next `lpc .` in that folder waited for it.

Runs with the stand-in lpws (tests/fixtures/lpc/fake_lpws.py) always, and end to end with the real lpws binary when one is
found: LPC_REAL_LPWS_DIR (a folder with lpws in it), else the newest Mac build in ~/Desktop/ada_codes/lp/.cache/m11/bin.
    python -m unittest tests.test_hub_lock_home -v
"""
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from lp.lpc import cmd_hub, out, paths, registry  # noqa: E402

FAKE = os.path.join(ROOT, "tests", "fixtures", "lpc", "fake_lpws.py")
BUDGET_MS = 300


def real_lpws_dir():
    d = os.environ.get("LPC_REAL_LPWS_DIR")
    if d:
        return d if os.path.isfile(os.path.join(d, "lpws")) else None
    if sys.platform != "darwin":
        return None
    c = sorted(glob.glob(os.path.expanduser("~/Desktop/ada_codes/lp/.cache/m11/bin/mac-*/lpws")), key=os.path.getmtime)
    for p in reversed(c):                  # a build that knows `hub` and LP_HOME (06302fe5 or newer)
        r = subprocess.run([p, "help"], capture_output=True, timeout=10)
        if b"lpws hub" in r.stdout + r.stderr:
            return os.path.dirname(p)
    return None


def _walk(d):
    got = []
    for base, dirs, files in os.walk(d):
        got += [os.path.relpath(os.path.join(base, x), d) for x in dirs + files]
    return sorted(got)


class Sandbox(unittest.TestCase):
    """A sandboxed HOME (must stay empty), its own LP_HOME, a project folder and a bin dir with the stand-in lpws."""
    REAL = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-hublock-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "realhome")       # what ~ is for every process here
        self.lphome = os.path.join(self.tmp, "lphome")
        self.proj = os.path.join(self.tmp, "proj")
        for d in (self.home, self.proj):
            os.makedirs(d)
        if self.REAL:
            self.bindir = real_lpws_dir()
            if not self.bindir:
                self.skipTest("no real lpws build with `hub` here (set LPC_REAL_LPWS_DIR)")
        else:
            self.bindir = os.path.join(self.tmp, "bin")
            os.makedirs(self.bindir)
            p = os.path.join(self.bindir, "lpws")
            with open(p, "w") as f:
                f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, FAKE))
            os.chmod(p, 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LPC_", "LP_")) and k != "LOGICPACKS_API_KEY"}
        env.update(HOME=self.home, USERPROFILE=self.home, LP_HOME=self.lphome, LPC_BIN_DIR=self.bindir, LPC_NO_BROWSER="1",
                   PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1",
                   LPC_API_BASE="http://127.0.0.1:%d" % registry.free_port())     # the LogicPacks API is down
        self.env = env
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._stop_all)

    def _stop_all(self):
        self.lpc("stop", "--all")
        h = cmd_hub.live_hub()
        if h:                                       # never leave a hub behind, whatever the test did
            os.kill(h["pid"], signal.SIGKILL)

    def lpc(self, *args, env=None, timeout=60):
        return subprocess.run([sys.executable, "-m", "lp.lpc.main"] + list(args), cwd=ROOT, env=env or self.env,
                              capture_output=True, timeout=timeout)

    def open(self, **extra):
        r = self.lpc(self.proj, "--json", "--no-open", env=dict(self.env, **extra))
        try:
            return r, json.loads(r.stdout.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            return r, None

    @property
    def lock(self):
        return os.path.join(self.lphome, "run", "hub.lock")


class TestHubDir(unittest.TestCase):
    def test_lp_home_wins_like_hub_rs(self):
        t = tempfile.mkdtemp(prefix="lpc-hubdir-")
        self.addCleanup(shutil.rmtree, t, True)
        lph = os.path.join(t, "lph")
        with mock.patch.dict(os.environ, {"LP_HOME": lph, "HOME": os.path.join(t, "h"), "USERPROFILE": os.path.join(t, "h")}):
            self.assertEqual(cmd_hub.hub_dir(), os.path.join(lph, "hub"))
        # empty LP_HOME counts as unset (hub.rs too); Windows finds the home folder through USERPROFILE
        with mock.patch.dict(os.environ, {"LP_HOME": "", "HOME": t, "USERPROFILE": t}):
            self.assertEqual(cmd_hub.hub_dir(), os.path.join(t, ".logicpacks", "hub"))


class LockCases:
    """The same checks against the stand-in and the real lpws."""

    def test_exception_in_start_releases_lock_then_next_is_fast(self):
        # in-process: the spawn itself raises (not an OSError: nothing in open_hub expects it)
        with mock.patch("subprocess.Popen", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cmd_hub.open_hub(os.path.realpath(self.proj), no_open=True)
        self.assertFalse(os.path.exists(self.lock), "the hub lock stayed held after an exception")
        # Ctrl-C while waiting for the hub: lock gone and the half-started hub stopped
        started = []
        real_popen = subprocess.Popen

        def popen(*a, **k):
            p = real_popen(*a, **k)
            started.append(p)
            return p
        with mock.patch("subprocess.Popen", side_effect=popen), \
                mock.patch.object(cmd_hub.time, "sleep", side_effect=KeyboardInterrupt), \
                mock.patch.object(cmd_hub, "LINE", "never printed: "):
            with self.assertRaises(KeyboardInterrupt):
                cmd_hub.open_hub(os.path.realpath(self.proj), no_open=True)
        self.assertFalse(os.path.exists(self.lock))
        self.assertEqual(len(started), 1)
        # lpc sent the kill (time.sleep is patched for the whole process above, so its own short wait may end early)
        try:
            rc = started[0].wait(timeout=5)
        except subprocess.TimeoutExpired:
            rc = None
        self.assertIsNotNone(rc, "the half-started hub was left running")
        if os.name != "nt":
            self.assertEqual(rc, -signal.SIGKILL, "the half-started hub ended by itself, lpc did not stop it")
        self.assertIsNone(cmd_hub.live_hub())
        # a second lpc in the same folder starts at once
        r, a = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((a["kind"], a["reused"]), ("hub", False))
        self.assertLess(a["ms"], BUDGET_MS, a)
        sys.stderr.write("\n[%s: hub start after a failed start %d ms] " % ("real" if self.REAL else "fake", a["ms"]))
        self.assertFalse(os.path.exists(self.lock))

    def test_lock_of_a_killed_lpc_is_broken_at_once(self):
        os.makedirs(os.path.dirname(self.lock), exist_ok=True)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        with open(self.lock, "w") as f:
            f.write(str(dead.pid))
        r, a = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(a["ms"], BUDGET_MS, a)
        with open(self.lock, "w"):                  # empty: killed between create and write
            pass
        os.utime(self.lock, (time.time() - 5, time.time() - 5))
        self.lpc("stop", "--all")
        r, a = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(a["reused"])
        self.assertLess(a["ms"], BUDGET_MS, a)
        self.assertFalse(os.path.exists(self.lock))

    def test_two_at_once_start_one_hub(self):
        res = [None, None]

        def go(i):
            res[i] = self.open()
        ts = [threading.Thread(target=go, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        for r, a in res:
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(a["reused"] for _, a in res), [False, True])
        self.assertEqual(res[0][1]["pid"], res[1][1]["pid"])
        self.assertFalse(os.path.exists(self.lock))

    def test_lp_home_only_nothing_in_home(self):
        """With LP_HOME set, nothing lands in HOME; lpc sees the hub lpws wrote there, reuses it and `stop --all` ends it."""
        r, a = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(a["reused"])
        hj = os.path.join(self.lphome, "hub", "hub.json")
        self.assertTrue(os.path.isfile(hj), _walk(self.lphome))
        with open(hj) as f:
            self.assertEqual(json.load(f)["pid"], a["pid"])
        r, b = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((b["reused"], b["pid"]), (True, a["pid"]))
        r = self.lpc("stop", "--all", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"hub"', r.stdout.decode())
        t0 = time.time()
        while registry.pid_alive(a["pid"]) and time.time() - t0 < 5:
            time.sleep(0.02)
        self.assertFalse(registry.pid_alive(a["pid"]), "lpc stop --all left the hub running")
        self.assertEqual(_walk(self.home), [], "written to HOME although LP_HOME is set")


@unittest.skipIf(os.name == "nt", "the stand-in lpws is a #! script; Windows runs the real lpws.exe cases (test_win_hub_jupyter, lpc-win-hub-jupyter)")
class TestFakeLpws(LockCases, Sandbox):
    def test_hub_that_fails_releases_lock(self):
        r, a = self.open(FAKE_LPWS_HUB_FAIL="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"fake failure", r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.lock))
        r, a = self.open()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(a["ms"], BUDGET_MS, a)

    def test_lock_held_by_live_lpc_gives_conflict(self):
        os.makedirs(os.path.dirname(self.lock), exist_ok=True)
        with open(self.lock, "w") as f:
            f.write(str(os.getpid()))               # this test process: alive, so not stale
        with mock.patch.object(cmd_hub.HubLock, "__init__", lambda s, wait=0.2: (setattr(s, "path", self.lock), setattr(s, "wait", wait))[0]):
            with self.assertRaises(out.Fail) as c:
                cmd_hub.open_hub(os.path.realpath(self.proj), no_open=True)
        self.assertEqual(c.exception.code, "conflict")
        self.assertTrue(os.path.exists(self.lock), "someone else's lock must not be removed")
        os.remove(self.lock)


class TestRealLpws(LockCases, Sandbox):
    REAL = True


if __name__ == "__main__":
    unittest.main()
