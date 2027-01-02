"""An on-demand keyd (LP_KEYD_IDLE) must not stop while a request is in flight, and must answer the requests it accepted
before it stopped. Before: the watchdog looked only at the time of the last accepted connection, so a call that took
longer than the idle time (a slow ticket check, a long stream) was cut off when the process exited; the caller saw
"Remote end closed connection without response" (502 at the guest). Seen as test_keyhost step_06 '/mcarol: 502' on the
the build host under load, where the managed injector runs with LP_MANAGED_IDLE=5."""
import os
import socket
import socketserver
import sys
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp import keyd  # noqa: E402


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class IdleRules(unittest.TestCase):
    def test_busy_is_never_idle(self):
        st = types.SimpleNamespace(last_activity=0.0, busy=1)
        self.assertFalse(keyd.idle_due(st, 5, now=3600.0))       # an hour since the call began, still running
        st.busy = 0
        self.assertTrue(keyd.idle_due(st, 5, now=3600.0))
        self.assertFalse(keyd.idle_due(st, 5, now=4.0))

    def test_a_state_without_the_counter_works_as_before(self):
        st = types.SimpleNamespace(last_activity=0.0)
        self.assertTrue(keyd.idle_due(st, 5, now=6.0))
        self.assertFalse(keyd.idle_due(st, 5, now=4.0))

    def test_drain_waits_for_the_calls_in_flight_and_gives_up_at_its_limit(self):
        c = Clock()
        st = types.SimpleNamespace(busy=2)

        def sleep(s):
            c.sleep(s)
            if c.t >= 1001.0:
                st.busy = 0                                       # the last answer went out after ~1 s
        self.assertTrue(keyd.drain(st, secs=30, clock=c, sleep=sleep))
        self.assertLess(c.t, 1002.0)
        st.busy = 1
        c2 = Clock()
        self.assertFalse(keyd.drain(st, secs=3, clock=c2, sleep=c2.sleep))
        self.assertGreaterEqual(c2.t, 1003.0)


class Counting(unittest.TestCase):
    """The real TServer: a connection counts from accept to the end of its handler."""

    def test_in_flight_from_accept_to_answer(self):
        go, inside = threading.Event(), threading.Event()

        class Slow(socketserver.StreamRequestHandler):
            def handle(self):
                inside.set()
                go.wait(30)
                self.wfile.write(b"done\n")

        srv = keyd.TServer(("127.0.0.1", 0), Slow)
        srv.st = types.SimpleNamespace(last_activity=0.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = socket.create_connection(srv.server_address, timeout=30)
            self.assertTrue(inside.wait(30))
            self.assertEqual(srv.st.busy, 1)
            self.assertFalse(keyd.idle_due(srv.st, 0.0, now=time.time() + 3600))   # idle time long gone, still busy
            go.set()
            self.assertEqual(c.makefile("rb").readline(), b"done\n")
            c.close()
            self.assertTrue(keyd.drain(srv.st, secs=30))
            self.assertEqual(srv.st.busy, 0)
            self.assertGreater(srv.st.last_activity, 0.0)        # the end of a call is activity too
        finally:
            go.set()
            srv.shutdown()
            srv.server_close()

    def test_a_request_accepted_before_the_stop_is_answered(self):
        """shutdown() while a handler runs, then drain (what serve() does before it exits): the answer still goes out."""
        go, inside = threading.Event(), threading.Event()

        class Slow(socketserver.StreamRequestHandler):
            def handle(self):
                inside.set()
                go.wait(30)
                self.wfile.write(b"answer\n")

        srv = keyd.TServer(("127.0.0.1", 0), Slow)
        srv.st = types.SimpleNamespace(last_activity=0.0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = socket.create_connection(srv.server_address, timeout=30)
        self.assertTrue(inside.wait(30))
        srv.shutdown()                                            # the idle watchdog (or lp keyd stop) fires now
        threading.Timer(0.2, go.set).start()
        self.assertTrue(keyd.drain(srv.st, secs=30))              # serve() waits here before the process ends
        self.assertEqual(c.makefile("rb").readline(), b"answer\n")
        c.close()
        srv.server_close()


    def test_a_stopping_server_frees_its_port_while_it_drains(self):
        """close_listeners() then drain (serve()'s order): while a call is still open the port is free for a new server
        and a new connect is refused at once instead of hanging unanswered."""
        go, inside = threading.Event(), threading.Event()

        class Slow(socketserver.StreamRequestHandler):
            def handle(self):
                inside.set()
                go.wait(30)
                self.wfile.write(b"answer\n")

        srv = keyd.TServer(("127.0.0.1", 0), Slow)
        srv.st = types.SimpleNamespace(last_activity=0.0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        c = socket.create_connection(srv.server_address, timeout=30)
        self.assertTrue(inside.wait(30))
        try:
            keyd.close_listeners(srv)
            self.assertEqual(srv.st.busy, 1)                      # the open call is still counted
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=5).close()
            again = keyd.TServer(("127.0.0.1", port), Slow)       # a new keyd binds the same port while we drain
            again.server_close()
            go.set()
            self.assertTrue(keyd.drain(srv.st, secs=30))
            self.assertEqual(c.makefile("rb").readline(), b"answer\n")
        finally:
            go.set()
            c.close()


@unittest.skipIf(sys.platform == "win32", "the CLI run below is the same on Windows; kept to unix for speed")
class RestartWithAnOpenConnection(unittest.TestCase):
    """The real CLI: `lp keyd restart` while a client holds an idle connection to the proxy (an agent's pooled keep-alive,
    a MITM CONNECT). Before: the old keyd kept both ports while it drained for up to 30 s, so the restart failed after
    ~20 s with 'port N or N+1 is taken'."""

    def test_restart_succeeds_at_once(self):
        import json
        import shutil
        import tempfile
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from helpers import User, free_port
        base = tempfile.mkdtemp(prefix="lp-keyd-restart-")
        u = User("solo", "http://127.0.0.1:%d" % free_port(), base)   # no registry listening there
        held = None
        try:
            u.lp("keyd", "start")
            with open(os.path.join(u.home, "keyd.json")) as f:
                first = json.load(f)
            held = socket.create_connection(("127.0.0.1", first["proxy_port"]), timeout=10)   # idle, never sends
            time.sleep(0.3)
            t0 = time.time()
            p = u.lp("keyd", "restart", check=False, timeout=60)
            took = time.time() - t0
            try:
                with open(os.path.join(u.home, "keyd.out"), encoding="utf-8", errors="replace") as f:
                    log = f.read()[-1500:]
            except OSError:
                log = ""
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr + "\nkeyd.out:\n" + log)
            self.assertLess(took, 15, "restart took %.1f s" % took)
            with open(os.path.join(u.home, "keyd.json")) as f:
                second = json.load(f)
            self.assertNotEqual(first["pid"], second["pid"])
            self.assertEqual(first["proxy_port"], second["proxy_port"])
            self.assertEqual(u.lp("keyd", "status", check=False).returncode, 0)
        finally:
            if held is not None:
                held.close()
            u.stop()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
