"""lp cloudflare with a fake npx that starts a grandchild (like npx -> npm -> node) and then hangs: lp gives up after the
short first-output timeout (env override), ends npx with everything it started, waits for it, and says why in --json.
Also: no Node/npx at all gives a clear error, reason node_missing, exit 1. POSIX only (process groups); Windows uses taskkill /T."""
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# fake npx: records its pid and its grandchild's pid in $FAKE_STATE/pids, then behaves as $FAKE_NPX_MODE says:
#   silent   print nothing, hang (npx still downloading wrangler, or npm's registry unreachable)
#   chatty   print a line, then hang without a link
#   link     print the Cloudflare link and code, then wait (a real sign-in waiting for approval)
FAKE_NPX = r'''import os, subprocess, sys, time
state, a = os.environ["FAKE_STATE"], sys.argv[1:]
assert a[:2] == ["--yes", "wrangler@4"], a
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])   # npm/node: same process group, not detached
with open(os.path.join(state, "pids"), "a") as f:
    f.write("%d %d\n" % (os.getpid(), g.pid))
mode = os.environ.get("FAKE_NPX_MODE", "silent")
if mode == "chatty":
    print("npm warn exec fetching wrangler@4", flush=True)
elif mode == "link" and a[2:4] == ["login", "--device"]:
    print("To authorize Wrangler, please visit:\n\n  https://dash.cloudflare.com/oauth2/device/verify\n", flush=True)
    print("and enter the code:\n\n  AbCd1234\n", flush=True)
time.sleep(300)
'''


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip().startswith("Z")


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.bin = os.path.join(self.t, "bin")
        os.makedirs(self.bin)
        py = os.path.join(self.t, "fake_npx.py")
        with open(py, "w") as f:
            f.write(FAKE_NPX)
        npx = os.path.join(self.bin, "npx")
        with open(npx, "w") as f:
            f.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, py))
        os.chmod(npx, os.stat(npx).st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, HOME=self.t, LP_HOME=os.path.join(self.t, ".lp"), FAKE_STATE=self.t, PYTHONPATH=ROOT,
                        LP_NO_UPDATE_CHECK="1", PATH=self.bin + os.pathsep + "/usr/bin:/bin", LP_CF_START_TIMEOUT="2")
        for k in ("LP_WRANGLER", "XDG_CONFIG_HOME", "CLOUDFLARE_API_TOKEN", "LP_CLOUDFLARE_WRANGLER", "LP_CF_LINK_TIMEOUT"):
            self.env.pop(k, None)

    def tearDown(self):
        for pid in self.pids():   # a failing test must not leave its own fakes behind either
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def pids(self):
        try:
            with open(os.path.join(self.t, "pids")) as f:
                return [int(x) for x in f.read().split()]
        except OSError:
            return []

    def assertAllGone(self):
        pids = self.pids()
        self.assertTrue(pids, "the fake npx never ran")
        end = time.time() + 5   # orphans are reaped by init shortly after they die
        while time.time() < end and any(alive(p) for p in pids):
            time.sleep(0.1)
        self.assertEqual([p for p in pids if alive(p)], [], "npx or its grandchild was left running")

    def lp(self, *args, **env):
        t0 = time.time()
        r = subprocess.run([sys.executable, "-m", "lp"] + list(args), env=dict(self.env, **env), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=90)
        ev = [json.loads(x) for x in r.stdout.splitlines() if x.startswith("{")]
        return r.returncode, ev, r.stdout + r.stderr, time.time() - t0



@unittest.skipIf(os.name == "nt", "process groups: POSIX")
class NpxNoOrphans(Base):
    def test_login_silent_npx_times_out_fast_and_leaves_nothing(self):
        for extra in ((), ("--new",)):
            with self.subTest(extra=extra):
                rc, ev, out, took = self.lp("cloudflare", "login", "--start", "--json", *extra)
                self.assertEqual(rc, 1, out)
                self.assertEqual((ev[-1]["event"], ev[-1]["state"], ev[-1]["reason"]), ("error", "failed", "start_timeout"), out)
                self.assertIn("LP_CF_START_TIMEOUT", ev[-1]["error"])
                self.assertLess(took, 30, "waited far past the 2 s first-output timeout")
                self.assertAllGone()
                self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-login.json")), "a dead sign-in stayed pending")
                os.remove(os.path.join(self.t, "pids"))

    def test_output_but_no_link_hits_the_link_timeout(self):
        rc, ev, out, took = self.lp("cloudflare", "login", "--start", "--json", FAKE_NPX_MODE="chatty", LP_CF_LINK_TIMEOUT="3")
        self.assertEqual(rc, 1, out)
        self.assertEqual(ev[-1]["reason"], "link_timeout", out)
        self.assertIn("fetching wrangler@4", ev[-1]["error"])
        self.assertLess(took, 30)
        self.assertAllGone()

    def test_link_then_logout_stops_the_tree(self):
        rc, ev, out, _ = self.lp("cloudflare", "login", "--start", "--json", FAKE_NPX_MODE="link")
        self.assertEqual(rc, 0, out)
        self.assertEqual((ev[-1]["state"], ev[-1]["code"]), ("waiting", "AbCd1234"))
        self.assertTrue(all(alive(p) for p in self.pids()), "the waiting sign-in must keep running after --start")
        rc, ev, out, _ = self.lp("cloudflare", "logout", "--json", FAKE_NPX_MODE="link")
        self.assertEqual(ev[-1]["state"], "signed_out", out)
        self.assertAllGone()

    def test_no_node_is_a_clear_error(self):
        empty = os.path.join(self.t, "empty")
        os.makedirs(empty)
        rc, ev, out, took = self.lp("cloudflare", "login", "--json", PATH=empty)
        self.assertEqual(rc, 1, out)
        self.assertEqual((ev[-1]["event"], ev[-1]["reason"]), ("error", "node_missing"), out)
        self.assertIn("Node.js is needed", ev[-1]["error"])
        self.assertLess(took, 30)
        rc, ev, out, _ = self.lp("cloudflare", "login", "--json", PATH=empty, LP_WRANGLER=os.path.join(empty, "nope"))
        self.assertEqual((rc, ev[-1]["reason"]), (1, "node_missing"), out)


@unittest.skipIf(os.name == "nt", "process groups: POSIX")
class InProcess(Base):
    """The same fake, called in-process: a wrangler call that times out, and Ctrl+C while waiting for the link."""
    def cf(self):
        sys.path.insert(0, ROOT)
        from lp import cflogin
        cflogin._WR = None
        return cflogin

    def test_run_timeout_kills_the_group(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            cf = self.cf()
            t0 = time.time()
            with self.assertRaises(cf.CfError) as c:
                cf._run(["whoami", "--json"], timeout=2)
            self.assertEqual(c.exception.reason, "timeout")
            self.assertLess(time.time() - t0, 20)
        self.assertAllGone()

    def test_ctrl_c_while_waiting_kills_the_group(self):
        for new in (False, True):
            with self.subTest(new=new), mock.patch.dict(os.environ, dict(self.env, LP_CF_START_TIMEOUT="60"), clear=True):
                cf = self.cf()

                def out(ev):   # the "starting" line comes after 4 s: the user presses Ctrl+C then
                    raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    cf.start_login(out, new=new)
                self.assertAllGone()
                self.assertFalse(os.path.exists(os.path.join(self.t, ".lp", "cloudflare-login.json")))
                os.remove(os.path.join(self.t, "pids"))

    def test_timeouts_from_env(self):
        cf = self.cf()
        with mock.patch.dict(os.environ, {"LP_CF_START_TIMEOUT": "7"}):
            self.assertEqual(cf._secs("LP_CF_START_TIMEOUT", 60), 7)
        for bad in ("", "abc", "0", "-5"):
            with mock.patch.dict(os.environ, {"LP_CF_START_TIMEOUT": bad}):
                self.assertEqual(cf._secs("LP_CF_START_TIMEOUT", 60), 60)
        self.assertEqual(cf.START_TIMEOUT, 60)


if __name__ == "__main__":
    unittest.main()
