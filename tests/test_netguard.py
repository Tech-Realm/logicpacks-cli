"""The suite's socket guard (tests/netguard/, put on by tests/conftest.py): it refuses and logs any try to leave the
computer, in the pytest process and in Python children, and lets loopback through. Nothing here sends a packet: the guard
refuses before the real connect, and 203.0.113.0/24 (TEST-NET-3) is never routed anyway."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(HERE, "netguard")
sys.path.insert(0, GUARD)
import lpc_netguard  # noqa: E402

FAR = ("203.0.113.9", 443)


@unittest.skipUnless(lpc_netguard.installed(), "the guard is on only under pytest (tests/conftest.py), LPC_NETGUARD unset")
class NetGuard(unittest.TestCase):
    def setUp(self):
        fd, self.log = tempfile.mkstemp(prefix="netguard-test-", suffix=".log")
        os.close(fd)
        self.addCleanup(os.remove, self.log)
        self.saved = lpc_netguard._STATE["log"]
        lpc_netguard._STATE["log"] = self.log          # this test's own log: the suite's log must stay clean
        self.addCleanup(lpc_netguard._STATE.__setitem__, "log", self.saved)

    def entries(self):
        return lpc_netguard.read(self.log)[0]

    def test_far_tcp_connect_is_refused_and_logged(self):
        s = socket.socket()
        self.addCleanup(s.close)
        with self.assertRaises(OSError) as c:
            s.connect(FAR)
        self.assertIn("netguard", str(c.exception))
        s2 = socket.socket()
        self.addCleanup(s2.close)
        with self.assertRaises(OSError):
            s2.connect_ex(FAR)
        with self.assertRaises(OSError):
            socket.create_connection(FAR, timeout=1)
        got = self.entries()
        self.assertTrue(got and all(e["what"] == "connect" and e["target"].startswith("203.0.113.9") for e in got), got)

    def test_lookup_of_an_internet_name_is_refused(self):
        for fn in (lambda: socket.getaddrinfo("api.logicpacks.io", 443), lambda: socket.gethostbyname("example.com")):
            with self.assertRaises(OSError):
                fn()
        self.assertEqual({e["what"] for e in self.entries()}, {"lookup"})

    def test_udp_sendto_far_is_refused_but_udp_connect_is_allowed(self):
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(u.close)
        with self.assertRaises(OSError):
            u.sendto(b"x", FAR)
        u.connect(("10.255.255.255", 1))               # sends nothing: how the tests learn the LAN address
        self.assertEqual([e["what"] for e in self.entries()], ["sendto"])

    def test_loopback_and_localhost_work(self):
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        threading.Thread(target=lambda: srv.accept()[0].close(), daemon=True).start()
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        socket.getaddrinfo("localhost", port)
        self.assertEqual(self.entries(), [])

    def test_python_child_is_guarded_through_pythonpath(self):
        code = ("import socket, sys\n"
                "try:\n    socket.create_connection(%r, timeout=1)\nexcept OSError as e:\n    print('refused', e)\n"
                "else:\n    print('connected')\n") % (FAR,)
        env = dict(os.environ, LPC_NETGUARD_LOG=self.log)
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertIn("refused", r.stdout, r.stderr)
        got = self.entries()
        self.assertEqual(len(got), 1, got)
        self.assertNotEqual(got[0]["pid"], os.getpid())
        self.assertIn(GUARD, os.environ.get("PYTHONPATH", "").split(os.pathsep))

    def test_child_without_socket_loads_nothing_more(self):
        """The guard waits for `import socket`: a child that never imports it loads no extra module."""
        code = "import sys; print(sorted(m for m in ('socket', 'json', 'errno', 'threading', 'lpc_netguard') if m in sys.modules))"
        env = dict(os.environ, LPC_NETGUARD_LOG=self.log)
        on = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        off = subprocess.run([sys.executable, "-c", code], env={k: v for k, v in env.items() if k != "LPC_NETGUARD_LOG"},
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(on.stdout, off.stdout, on.stderr)
        self.assertNotIn("lpc_netguard", on.stdout)

    def test_allow_list(self):
        os.environ["LPC_NETGUARD_ALLOW"] = "203.0.113.9"
        self.addCleanup(os.environ.pop, "LPC_NETGUARD_ALLOW", None)
        self.assertTrue(lpc_netguard._allowed_host("203.0.113.9"))
        self.assertFalse(lpc_netguard._allowed_host("203.0.113.10"))

    def test_log_lines_are_json(self):
        with self.assertRaises(OSError):
            socket.socket().connect(FAR)
        with open(self.log) as f:
            for ln in f:
                self.assertEqual(set(json.loads(ln)), {"pid", "argv", "what", "target", "test"})


class NoLookup(unittest.TestCase):
    """The guard decides on a name without asking DNS anything: on the hosted Macs a lookup of the computer's own name
    stalled past a test's whole budget. Runs with or without the guard on (only its decision function is used)."""

    def test_refusing_a_name_does_no_lookup_of_its_own(self):
        real = dict(lpc_netguard._REAL)
        saved = lpc_netguard._STATE["own"]

        def no_lookup(*a, **k):
            raise AssertionError("the guard looked up %r" % (a[:1],))
        lpc_netguard._REAL.update(getaddrinfo=no_lookup, socket=real.get("socket", socket.socket),
                                  connect=real.get("connect", socket.socket.connect))
        lpc_netguard._STATE["own"] = None
        try:
            self.assertFalse(lpc_netguard._allowed_host("github.com"))
            self.assertFalse(lpc_netguard._allowed_host("203.0.113.9"))
            self.assertTrue(lpc_netguard._allowed_host("127.0.0.1"))
            self.assertTrue(lpc_netguard._allowed_host("localhost"))
        finally:
            lpc_netguard._REAL.clear()
            lpc_netguard._REAL.update(real)
            lpc_netguard._STATE["own"] = saved



if __name__ == "__main__":
    unittest.main()
