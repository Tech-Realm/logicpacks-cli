"""wrangler pages deploy (and every other deploy step) runs in its own process group with a time limit: after a timeout,
Ctrl-C (SIGINT) or SIGTERM nothing of it is left, checked by process group id with tests/fakes/wrangler_pgroup.py in hang mode.

Unit tests call lp.deploy._run_step in-process; the E2E classes run the real commands (`python -m lp deploy --cloudflare`
and `python -m lp.lpc.main deploy`) against the fake Cloudflare of tests/fakeconn.py. POSIX only (process groups);
Windows uses CREATE_NEW_PROCESS_GROUP + taskkill /T /F through the same helper (lp/cflogin.py _kill_tree).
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
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from lp import deploy as D  # noqa: E402
from lp.util import LpError  # noqa: E402

FAKE = os.path.join(ROOT, "tests", "fakes", "wrangler_pgroup.py")
POSIX = os.name != "nt"


def members(pgid):
    """Live (not zombie) processes in process group pgid."""
    r = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        p = line.split()
        if len(p) >= 3 and p[1].isdigit() and int(p[1]) == pgid and not p[2].startswith("Z"):
            out.append(int(p[0]))
    return out


@unittest.skipUnless(POSIX, "process groups: POSIX (Windows: taskkill /T, CI)")
class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="lp-wpg-")
        self.pidfile = os.path.join(self.t, "pids")
        self.env = {"FAKE_WRANGLER_PIDS": self.pidfile, "FAKE_WRANGLER_MODE": "hang"}
        self.p = mock.patch.dict(os.environ, self.env)
        self.p.start()
        for k in ("LP_WRANGLER_TIMEOUT", "LP_DEPLOY_STEP_TIMEOUT"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.p.stop()
        for _pid, pgid, g in self.recs():   # a failing test must not leave its fakes behind
            for x in members(pgid) + [g]:
                try:
                    os.kill(x, signal.SIGKILL)
                except OSError:
                    pass
        shutil.rmtree(self.t, ignore_errors=True)

    def recs(self):
        try:
            with open(self.pidfile) as f:
                return [tuple(int(x) for x in ln.split()) for ln in f if ln.strip()]
        except OSError:
            return []

    def wait_recs(self, n=1, secs=20):
        end = time.time() + secs
        while time.time() < end:
            if len(self.recs()) >= n:
                return self.recs()
            time.sleep(0.05)
        self.fail("fake wrangler never started")

    def assertGroupGone(self):
        recs = self.recs()
        self.assertTrue(recs, "fake wrangler never started")
        for pid, pgid, g in recs:
            self.assertEqual(pid, pgid, "wrangler must lead its own process group")
            self.assertNotEqual(pgid, os.getpgid(0), "wrangler must not share the test's process group")
            end, left = time.time() + 5, None
            while time.time() < end:
                left = members(pgid)
                if not left:
                    break
                time.sleep(0.05)
            self.assertEqual(left, [], "processes left in wrangler's group %d" % pgid)

    def cmd(self):
        return [sys.executable, FAKE, "pages", "deploy", self.t, "--project-name", "x", "--branch", "main"]


class RunStep(Base):
    def test_timeout_kills_the_whole_group(self):
        t0 = time.time()
        with self.assertRaises(D.StepError) as e:
            D._run_step(self.cmd(), "uploading", timeout=1.5)
        self.assertEqual((e.exception.reason, e.exception.code), ("timeout", 11))
        self.assertIn("reason: timeout", str(e.exception))
        self.assertIn("LP_WRANGLER_TIMEOUT", str(e.exception))
        self.assertIn("Uploading", str(e.exception))   # the output so far is in the error
        self.assertLess(time.time() - t0, 10)
        self.assertGroupGone()

    def test_sigterm_ignored_goes_on_to_sigkill(self):
        os.environ["FAKE_WRANGLER_MODE"] = "stubborn"
        t0 = time.time()
        with self.assertRaises(D.StepError):
            D._run_step(self.cmd(), "uploading", timeout=1.0)
        self.assertLess(time.time() - t0, 15)
        self.assertGroupGone()

    def test_env_limit_for_wrangler_and_for_build_steps(self):
        os.environ["LP_WRANGLER_TIMEOUT"] = "1"
        with self.assertRaises(D.StepError) as e:
            D._run_step(self.cmd(), "uploading")   # no timeout= : wrangler is detected, LP_WRANGLER_TIMEOUT applies
        self.assertEqual(e.exception.reason, "timeout")
        self.assertGroupGone()
        self.assertEqual(D._step_timeout(["npm", "run", "build"]), D.BUILD_TIMEOUT)
        self.assertEqual(D._step_timeout(["npx", "--yes", "wrangler@4", "deploy"]), 1.0)
        os.environ["LP_DEPLOY_STEP_TIMEOUT"] = "0"
        self.assertIsNone(D._step_timeout(["npm", "ci"]))   # 0 = no limit
        os.environ["LP_WRANGLER_TIMEOUT"] = "soon"
        self.assertEqual(D._step_timeout(["wrangler", "deploy"]), D.WRANGLER_TIMEOUT)
        os.environ["LP_DEPLOY_STEP_TIMEOUT"] = "1"
        with self.assertRaises(D.StepError) as e:
            D._run_step([sys.executable, "-c", "import time; time.sleep(60)"], "building")
        self.assertIn("LP_DEPLOY_STEP_TIMEOUT", str(e.exception))

    def test_ctrl_c_kills_the_group_then_goes_on(self):
        import threading
        import _thread

        def interrupt():
            self.wait_recs()
            _thread.interrupt_main()   # what Ctrl-C does: KeyboardInterrupt in the main thread
        threading.Thread(target=interrupt, daemon=True).start()
        with self.assertRaises(KeyboardInterrupt):
            D._run_step(self.cmd(), "uploading", timeout=60)
        self.assertGroupGone()

    def test_leftover_helper_after_success_is_ended(self):
        os.environ["FAKE_WRANGLER_MODE"] = "straggler"
        t0 = time.time()
        r = D._run_step(self.cmd(), "uploading", timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("https://abc123.straggler.pages.dev", r.stdout)   # the last lines are kept although the pipe was held
        self.assertLess(time.time() - t0, 10)
        self.assertGroupGone()

    def test_escaped_pipe_holder_does_not_stretch_the_timeout(self):
        # a grandchild that left the group (setsid / a daemon) and still holds the stdout pipe: closing the pipe under the
        # blocked reader used to wait until it exited (40 s in review; forever for a daemon)
        os.environ["FAKE_WRANGLER_MODE"] = "escaped"
        t0 = time.time()
        with self.assertRaises(D.StepError) as e:
            D._run_step(self.cmd(), "uploading", timeout=2)
        self.assertEqual(e.exception.reason, "timeout")
        self.assertLess(time.time() - t0, 14)
        self.assertGroupGone()

    def test_escaped_pipe_holder_after_success(self):
        os.environ["FAKE_WRANGLER_MODE"] = "escaped-ok"
        t0 = time.time()
        r = D._run_step(self.cmd(), "uploading", timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("https://abc123.straggler.pages.dev", r.stdout)
        self.assertLess(time.time() - t0, 12)
        self.assertGroupGone()

    def test_limit_values(self):
        for v, want in (("0", None), ("-1", D.WRANGLER_TIMEOUT), ("-0.5", D.WRANGLER_TIMEOUT), ("", D.WRANGLER_TIMEOUT),
                        ("x", D.WRANGLER_TIMEOUT), ("2.5", 2.5)):
            os.environ["LP_WRANGLER_TIMEOUT"] = v
            self.assertEqual(D._step_timeout(["wrangler", "pages", "deploy"]), want, v)

    def test_ctrl_c_says_why(self):
        import threading
        import _thread

        def interrupt():
            self.wait_recs()
            _thread.interrupt_main()
        threading.Thread(target=interrupt, daemon=True).start()
        with self.assertRaises(D.StepInterrupted) as e:
            D._run_step(self.cmd(), "uploading", timeout=60)
        self.assertIsInstance(e.exception, KeyboardInterrupt)
        self.assertIn("reason: interrupted", e.exception.message)
        self.assertGroupGone()

    @unittest.skipIf(signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL, "SIGTERM has a handler in this runner")
    def test_sigterm_in_process(self):
        import threading

        def term():
            self.wait_recs()
            time.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=term, daemon=True).start()
        with self.assertRaises(D.StepTerminated) as e:
            D._run_step(self.cmd(), "uploading", timeout=60)
        self.assertEqual((e.exception.code, e.exception.reason), (128 + signal.SIGTERM, "terminated"))
        self.assertIn("reason: terminated", e.exception.message)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)   # the handler is put back
        self.assertGroupGone()

    @unittest.skipIf(signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL, "SIGTERM has a handler in this runner")
    def test_signals_during_the_kill_are_ignored(self):
        # a second Ctrl-C and a SIGTERM while lp waits out the TERM grace of a stubborn wrangler: no traceback from inside
        # the handler, and the group is still ended (SIGKILL after the grace)
        import threading
        import _thread
        os.environ["FAKE_WRANGLER_MODE"] = "stubborn"

        def interrupt():
            self.wait_recs()
            _thread.interrupt_main()
            time.sleep(1.0)
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
        threading.Thread(target=interrupt, daemon=True).start()
        old_int = signal.getsignal(signal.SIGINT)
        with self.assertRaises(D.StepInterrupted):
            D._run_step(self.cmd(), "uploading", timeout=60)
        self.assertIs(signal.getsignal(signal.SIGINT), old_int)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertGroupGone()

    def test_missing_tool(self):
        with self.assertRaises(D.StepError) as e:
            D._run_step([os.path.join(self.t, "no-such-wrangler"), "pages", "deploy"], "uploading")
        self.assertEqual((e.exception.reason, e.exception.code), ("missing", 9))
        self.assertIsInstance(e.exception, LpError)

    def test_failing_step_is_still_a_result(self):
        r = D._run_step([sys.executable, "-c", "print('boom'); raise SystemExit(3)"], "building", timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "boom"))

    def test_exit_codes_match_lpcs_table(self):
        from lp.lpc import out
        names = {"failed": "error", "missing": "missing_dependency", "timeout": "timeout", "interrupted": "interrupted",
                 "terminated": "terminated"}
        for reason, (code, _m) in D.STEP_REASONS.items():
            self.assertEqual(out.CODE[names[reason]], code, reason)


class LpcShape(unittest.TestCase):
    """lpc's --json error for a step that was interrupted or terminated (lp/lpc/out.py)."""

    def run_json(self, exc):
        import io
        from lp.lpc import out

        def fn(_a):
            sys.stdout.write("  uploading to your Cloudflare Pages project ...\n")   # a stale progress line on stdout
            raise exc
        real = sys.stdout
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LPC_JSON": "1"}), mock.patch.object(sys, "stderr", io.StringIO()):
            sys.stdout = buf
            try:
                rc = out.run("deploy", fn, [])
            finally:
                sys.stdout = real
        return rc, json.loads(buf.getvalue())

    def test_terminated(self):
        rc, obj = self.run_json(D.StepTerminated("uploading: got SIGTERM; stopped it (reason: terminated)", signal.SIGTERM))
        self.assertEqual((rc, obj["exit_code"], obj["error"]["code"]), (143, 143, "terminated"))
        self.assertIn("reason: terminated", obj["error"]["message"])
        self.assertNotIn("text", obj)

    def test_hangup(self):
        rc, obj = self.run_json(D.StepTerminated("uploading: got SIGHUP (reason: terminated)", 1))
        self.assertEqual((rc, obj["exit_code"], obj["error"]["code"]), (129, 129, "terminated"))

    def test_interrupted(self):
        rc, obj = self.run_json(D.StepInterrupted("uploading: Ctrl-C; stopped it (reason: interrupted)"))
        self.assertEqual((rc, obj["error"]["code"]), (130, "interrupted"))
        self.assertIn("reason: interrupted", obj["error"]["message"])
        self.assertNotIn("text", obj)

    def test_fail_exit_must_fit_the_name(self):
        from lp.lpc import out
        self.assertEqual(out.Fail("terminated", "x", exit=129).exit_code, 129)
        with self.assertRaises(ValueError):
            out.Fail("terminated", "x", exit=1)


class E2E(Base):
    """The real commands, with the fake Cloudflare (tests/fakeconn.py) and the hanging fake wrangler."""

    def setUp(self):
        super().setUp()
        from lp import cflogin
        if any(os.path.exists(os.path.join(d, "wrangler")) for d in cflogin.NODE_DIRS):
            self.skipTest("a shared wrangler copy is installed here (cflogin.NODE_DIRS): it would run instead of the fake")
        from fakeconn import ACC, CF_TOKEN, FakeConn
        self.f = FakeConn()
        self.f.start()
        self.site = os.path.join(self.t, "site")
        os.makedirs(self.site)
        with open(os.path.join(self.site, "index.html"), "w") as fh:
            fh.write("<h1>hi</h1>")
        self.penv = dict(os.environ, **self.f.env())
        for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "LPD_BRANCH", "GITHUB_HEAD_REF", "GITHUB_REF_NAME",
                  "CF_PAGES_BRANCH", "LP_DEBUG", "XDG_CONFIG_HOME"):
            self.penv.pop(k, None)
        self.penv.update(PYTHONPATH=ROOT, LP_HOME=os.path.join(self.t, "home"), LP_MASTER_BACKEND="file",
                         LP_NO_UPDATE_CHECK="1", LP_WRANGLER="%s %s" % (sys.executable, FAKE), LP_CF_API=self.f.base + "/cf/client/v4")
        self.cf_token, self.acc = CF_TOKEN, ACC

    def tearDown(self):
        self.f.stop()
        super().tearDown()

    def lpc_connect(self):
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "connect", "cloudflare", "--token-stdin", "--json"],
                           input=self.cf_token + "\n", capture_output=True, text=True, env=self.penv, cwd=self.t, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def lp_cmd(self):
        env = dict(self.penv, CLOUDFLARE_API_TOKEN=self.cf_token, CLOUDFLARE_ACCOUNT_ID=self.acc["id"])
        return [sys.executable, "-m", "lp", "deploy", "--cloudflare", "--path", self.site, "--app", "wpg-site"], env

    def lpc_cmd(self):
        return [sys.executable, "-m", "lp.lpc.main", "deploy", self.site, "--name", "wpg-site", "--json"], self.penv

    def run_timeout(self, cmd, env):
        env = dict(env, LP_WRANGLER_TIMEOUT="2")
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=self.t, timeout=90)
        self.assertLess(time.time() - t0, 60)
        self.assertEqual(r.returncode, 11, r.stdout + r.stderr)
        self.assertNotIn(self.cf_token, r.stdout + r.stderr)
        self.assertGroupGone()
        return r

    def run_signal(self, cmd, env, sig):
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=self.t)
        try:
            self.wait_recs(secs=60)
            time.sleep(0.3)
            p.send_signal(sig)
            out, err = p.communicate(timeout=30)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        self.assertGroupGone()
        return p.returncode, out, err

    def test_lp_deploy_cloudflare_timeout(self):
        r = self.run_timeout(*self.lp_cmd())
        self.assertIn("reason: timeout", r.stderr)

    def test_lp_deploy_cloudflare_ctrl_c(self):
        code, out, err = self.run_signal(*self.lp_cmd(), signal.SIGINT)
        self.assertEqual(code, 130, out + err)

    def test_lp_deploy_cloudflare_sigterm(self):
        code, out, err = self.run_signal(*self.lp_cmd(), signal.SIGTERM)
        self.assertEqual(code, 128 + signal.SIGTERM, out + err)
        self.assertIn("reason: terminated", err)
        self.assertNotIn("Traceback", err)

    def test_lp_deploy_cloudflare_still_deploys(self):
        cmd, env = self.lp_cmd()
        env = dict(env, FAKE_WRANGLER_MODE="")   # the plain fake: uploads to the fake Cloudflare, prints the pages.dev URL
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=self.t, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("wpg-site.pages.dev", r.stdout)

    def test_lpc_deploy_timeout_json(self):
        self.lpc_connect()
        r = self.run_timeout(*self.lpc_cmd())
        err = json.loads(r.stdout)["error"]
        self.assertEqual(err["code"], "timeout")
        self.assertIn("reason: timeout", err["message"])

    def test_lpc_deploy_ctrl_c(self):
        self.lpc_connect()
        code, out, err = self.run_signal(*self.lpc_cmd(), signal.SIGINT)
        self.assertEqual(code, 130, out + err)
        obj = json.loads(out)
        self.assertEqual((obj["exit_code"], obj["error"]["code"]), (130, "interrupted"))
        self.assertIn("reason: interrupted", obj["error"]["message"])
        self.assertNotIn("text", obj)
        self.assertNotIn(self.cf_token, out + err)

    def test_lpc_deploy_sigterm_json(self):
        self.lpc_connect()
        code, out, err = self.run_signal(*self.lpc_cmd(), signal.SIGTERM)
        self.assertEqual(code, 128 + signal.SIGTERM, out + err)
        obj = json.loads(out)
        self.assertEqual((obj["exit_code"], obj["error"]["code"]), (143, "terminated"))
        self.assertIn("reason: terminated", obj["error"]["message"])
        self.assertNotIn("Traceback", err)
        self.assertNotIn(self.cf_token, out + err)

    def test_lpc_deploy_escaped_pipe_holder(self):
        self.lpc_connect()
        cmd, env = self.lpc_cmd()
        env = dict(env, FAKE_WRANGLER_MODE="escaped", LP_WRANGLER_TIMEOUT="2")
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=self.t, timeout=90)
        self.assertLess(time.time() - t0, 30)
        self.assertEqual(r.returncode, 11, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["error"]["code"], "timeout")
        self.assertGroupGone()


if __name__ == "__main__":
    unittest.main()
