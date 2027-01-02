"""lpc doctor never stalls on DNS (lp/lpc/netprobe.py): a resolver that hangs 10 s (what musl/glibc do offline) must not
hold doctor past its budget (1.5 s default, --timeout S). Also: offline vs slow states, the per-run cache, the --timeout
flag, and that doctor's JSON keeps its keys (only new ones added). One test runs the real command in a child process."""
import contextlib
import io
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SLACK = float(os.environ.get("LP_TUI_SLACK") or os.environ.get("LPC_SLACK") or 1)

from lp.lpc import cmd_doctor, main as lpcmain, netprobe  # noqa: E402

REAL_GAI = socket.getaddrinfo
OLD_ROWS = {("system", "platform"), ("binaries", "lpws"), ("binaries", "m70"), ("binaries", "cloudflared"),
            ("binaries", "version"), ("local ai", "ollama"), ("local ai", "lm studio"), ("ports", "127.0.0.1"),
            ("logicpacks", "api"), ("logicpacks", "signed in"), ("keys", "OPENAI_API_KEY"), ("tools", "git")}


def _numeric(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class FakeResolver:
    """socket.getaddrinfo stand-in: numeric hosts resolve for real (no network needed, like a real resolver); names
    sleep `delay` seconds (released early at test end) and then fail like an offline resolver, or fail at once."""

    def __init__(self, delay=10.0, fail=True):
        self.delay, self.fail = delay, fail
        self.calls = []
        self.release = threading.Event()

    def __call__(self, host, port, *a, **kw):
        if host is None or _numeric(str(host)):
            return REAL_GAI(host, port, *a, **kw)
        self.calls.append(host)
        self.release.wait(self.delay)
        if self.fail:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", port))]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lpc-np-")
        env = {k: v for k, v in os.environ.items() if not k.startswith("LPC_") and k != "LOGICPACKS_API_KEY"}
        env.update(LP_HOME=os.path.join(self.tmp, "home"), LPC_NO_BROWSER="1",
                   LPC_API_BASE="https://api.lpc-test.example")      # never the real API; a fresh cache key
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        netprobe.reset()
        self.addCleanup(netprobe.reset)

    def fake(self, **kw):
        r = FakeResolver(**kw)
        p = mock.patch.object(socket, "getaddrinfo", r)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(r.release.set)      # let the hung daemon threads finish after the test
        return r

    def doctor(self, argv):
        o, e = io.StringIO(), io.StringIO()
        t0 = time.monotonic()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = lpcmain.main(["doctor"] + argv)
        return rc, o.getvalue(), e.getvalue(), time.monotonic() - t0


class TestNetprobe(Base):
    def test_hung_resolver_is_slow_within_budget(self):
        self.fake(delay=10)
        t0 = time.monotonic()
        d = netprobe.dns(["a.example", "b.example"], budget=0.4)
        el = time.monotonic() - t0
        self.assertEqual(d["state"], "slow")
        self.assertLess(el, 0.4 + 0.3 * SLACK)
        self.assertFalse(d["hosts"]["a.example"]["done"])

    def test_failing_resolver_is_offline_fast(self):
        self.fake(delay=0)
        t0 = time.monotonic()
        d = netprobe.dns(["a.example"], budget=1.5)
        self.assertEqual(d["state"], "offline")
        self.assertLess(time.monotonic() - t0, 0.5 * SLACK)
        self.assertIn("cannot resolve", d["hosts"]["a.example"]["detail"])

    def test_resolving_is_ok(self):
        self.fake(delay=0, fail=False)
        d = netprobe.dns(["a.example"], budget=1.5)
        self.assertEqual(d["state"], "ok")
        self.assertTrue(d["hosts"]["a.example"]["ok"])

    def test_lookups_run_in_parallel(self):
        self.fake(delay=0.3, fail=False)
        t0 = time.monotonic()
        d = netprobe.dns(["h%d.example" % i for i in range(6)], budget=3)
        self.assertEqual(d["state"], "ok")
        self.assertLess(time.monotonic() - t0, 0.3 + 0.5 * SLACK)      # serial would be 1.8 s

    def test_cached_per_run(self):
        r = self.fake(delay=0, fail=False)
        j1 = netprobe.start_resolve("same.example")
        j2 = netprobe.start_resolve("same.example")
        self.assertIs(j1, j2)
        netprobe.dns(["same.example"], budget=1)
        self.assertEqual(r.calls.count("same.example"), 1)
        netprobe.reset()
        netprobe.dns(["same.example"], budget=1)
        self.assertEqual(r.calls.count("same.example"), 2)

    def test_tcp_local(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        done, ok, _, _ = netprobe.start_tcp("127.0.0.1", s.getsockname()[1], 0.5).wait(time.monotonic() + 1)
        self.assertTrue(done and ok)

    def test_call_deadline(self):
        ev = threading.Event()
        self.addCleanup(ev.set)
        t0 = time.monotonic()
        self.assertEqual(netprobe.call(lambda: ev.wait(10), time.monotonic() + 0.2), (False, None))
        self.assertLess(time.monotonic() - t0, 0.5 * SLACK)
        self.assertEqual(netprobe.call(lambda: 7, time.monotonic() + 1), (True, 7))

    def test_parse_budget(self):
        self.assertEqual(netprobe.parse_budget("2"), 2.0)
        for bad in ("0", "-1", "abc", "61", "nan"):
            with self.assertRaises(ValueError):
                netprobe.parse_budget(bad)


class TestDoctorOffline(Base):
    def test_hung_resolver_doctor_under_2s(self):
        self.fake(delay=10)
        rc, out, _, el = self.doctor(["--json"])
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0 * SLACK, "doctor took %.2f s with a 10 s resolver" % el)
        res = json.loads(out)
        self.assertEqual(res["network"]["dns"], "slow")
        self.assertEqual(res["network"]["budget_s"], 1.5)
        rows = {(r["group"], r["name"]): r for r in res["checks"]}
        self.assertTrue(OLD_ROWS <= set(rows), OLD_ROWS - set(rows))
        for r in res["checks"]:
            self.assertEqual(set(r), {"group", "name", "ok", "detail"})
        self.assertFalse(rows[("network", "dns")]["ok"])
        self.assertIn("slow", rows[("network", "dns")]["detail"])
        self.assertFalse(rows[("logicpacks", "api")]["ok"])
        self.assertIn("not answering", rows[("logicpacks", "api")]["detail"])
        self.assertTrue(res["ok"])

    def test_hung_resolver_human_output(self):
        self.fake(delay=10)
        rc, out, _, el = self.doctor([])
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0 * SLACK)
        self.assertIn("dns", out)
        self.assertIn("slow: no answer", out)
        self.assertIn("not answering", out)

    def test_offline_resolver_says_offline(self):
        self.fake(delay=0)
        rc, out, _, el = self.doctor(["--json"])
        self.assertEqual(rc, 0)
        self.assertLess(el, 2.0 * SLACK)
        res = json.loads(out)
        self.assertEqual(res["network"]["dns"], "offline")
        dns = [r for r in res["checks"] if r["name"] == "dns"][0]
        self.assertIn("offline", dns["detail"])

    def test_timeout_flag(self):
        self.fake(delay=10)
        for argv in (["--timeout", "0.3", "--json"], ["--json", "--timeout=0.3"]):
            netprobe.reset()
            rc, out, _, el = self.doctor(argv)
            self.assertEqual(rc, 0)
            self.assertLess(el, 0.3 + 0.6 * SLACK)
            self.assertEqual(json.loads(out)["network"]["budget_s"], 0.3)

    def test_timeout_flag_bad(self):
        for argv in (["--timeout", "abc"], ["--timeout"], ["--timeout=0"], ["--zzz"]):
            rc, _, err, _ = self.doctor(argv)
            self.assertEqual(rc, 2, argv)

    def test_local_ai_still_checked_offline(self):
        self.fake(delay=10)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        with mock.patch.object(cmd_doctor, "LOCAL_AI", (("ollama", s.getsockname()[1]), ("lm studio", 1))):
            rc, out, _, _ = self.doctor(["--json"])
        rows = {(r["group"], r["name"]): r for r in json.loads(out)["checks"]}
        self.assertTrue(rows[("local ai", "ollama")]["ok"])
        self.assertFalse(rows[("local ai", "lm studio")]["ok"])


SITE = '''import socket, ipaddress, time
_real = socket.getaddrinfo
def _gai(host, port, *a, **kw):
    try:
        ipaddress.ip_address(str(host))
        return _real(host, port, *a, **kw)
    except ValueError:
        time.sleep(10)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
socket.getaddrinfo = _gai
'''


class TestDoctorProcess(Base):
    """The real command (`python -m lp.lpc.main doctor --json`) in a child whose resolver hangs 10 s."""

    def test_real_command_under_2s(self):
        site = os.path.join(self.tmp, "site")
        os.makedirs(site)
        with open(os.path.join(site, "sitecustomize.py"), "w") as f:
            f.write(SITE)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([site, ROOT]))
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-m", "lp.lpc.main", "doctor", "--json"], env=env, cwd=self.tmp,
                           capture_output=True, timeout=30)
        el = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr.decode(errors="replace"))
        res = json.loads(r.stdout)
        self.assertEqual(res["network"]["dns"], "slow")
        self.assertLess(el, 2.0 * SLACK, "lpc doctor --json took %.2f s" % el)


if __name__ == "__main__":
    unittest.main()
