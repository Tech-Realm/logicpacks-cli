"""lpc gpu with LogicPacks credits when the LogicPacks API is down (OFF-13, OFF-14, OFF-15; owner M5).

The pool's HTTP (lp/gpurent/providers.pool_http) gives up fast (connect 3 s, the whole GET within 6 s: providers.QUICK_S),
says one plain sentence (never the server's body, a Python dict or an errno) and find_offers turns "the API is the only
reason" into exit 4 api_unavailable. The rent and the stop wait long for their answer; a quiet stop says it may still bill.
Ported from lpc/wf-off-gpu-prices (e3eb9458, 4bb66f82) onto 1.1.1's messages, kinds and timeouts (0e46f9c7).
Local servers only: nothing leaves this machine, nothing is rented.
"""
import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lp.gpurent import providers, session
from lp.util import LpError

RAW = "RAW_BODY_MARKER_7f3a"


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        st, body = self.server.answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(st)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _Srv(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):        # no reverse DNS (socket.getfqdn) in bind
        socket.socket.bind(self.socket, self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def _serve(status, body):
    s = _Srv(("127.0.0.1", 0), _H)
    s.answer = (status, body)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, "http://127.0.0.1:%d" % s.server_address[1]


class _Blackhole:
    """accepts the connection and never answers"""

    def __init__(self):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(16)
        self.url = "http://127.0.0.1:%d" % self.s.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._acc, daemon=True).start()

    def _acc(self):
        while True:
            try:
                self.conns.append(self.s.accept()[0])
            except OSError:
                return

    def close(self):
        for c in self.conns:
            c.close()
        self.s.close()


def _closed_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port


class _Cred:
    route = "credits"
    signed_in = True
    api = True
    why = None

    def __init__(self, base):
        self.api_base = base

    def headers(self):
        return {"Authorization": "Bearer lpk_fake_never_sent_anywhere"}


def _pool(base):
    providers.reset()
    p = providers.PoolRental()
    patch = mock.patch.object(providers, "_gpu_credentials", return_value=_Cred(base))
    return p, patch


def _plain(text):
    return RAW not in text and "Errno" not in text and "{" not in text and "urlopen" not in text


class TestPoolHttp(unittest.TestCase):
    def tearDown(self):
        providers.reset()

    def test_503_is_api_down_plain(self):
        s, url = _serve(503, {"code": "maintenance", "message": RAW})
        try:
            p, patch = _pool(url)
            with patch, self.assertRaises(LpError) as cm:
                p.offers("RTX4090")
        finally:
            s.shutdown()
            s.server_close()
        e = cm.exception
        self.assertTrue(providers.is_api_down(e))
        self.assertEqual((e.lpc, e.code, e.http), ("api_unavailable", 12, 503))
        self.assertEqual(str(e), providers.API_DOWN)
        self.assertTrue(e.unreachable)          # session.find_offers counts it as "did not answer"
        self.assertTrue(_plain(str(e)), str(e))

    def test_refused_is_api_down_plain(self):
        p, patch = _pool(_closed_url())
        with patch, self.assertRaises(LpError) as cm:
            p.offers("RTX4090")
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertEqual(cm.exception.lpc, "api_unavailable")
        self.assertEqual(str(cm.exception), providers.API_DOWN)

    def test_blackhole_gives_up_within_6s(self):
        bh = _Blackhole()
        try:
            p, patch = _pool(bh.url)
            t0 = time.monotonic()
            with patch, self.assertRaises(LpError) as cm:
                p.offers("RTX4090")
            took = time.monotonic() - t0
        finally:
            bh.close()
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertGreater(took, providers.QUICK_S - 0.5)       # the whole budget went to waiting for the answer ...
        self.assertLess(took, providers.QUICK_S + 1.0)          # ... and not a moment past it (slack for a busy machine)
        self.assertLessEqual(providers.CONNECT_S + providers.READ_S, providers.QUICK_S)
        self.assertLessEqual(providers.QUICK_S, 6.0)
        self.assertLessEqual(providers.CONNECT_S, 3.0)

    def test_connect_deadline_is_shared_by_every_address(self):
        """api.logicpacks.io has 4 addresses: 4 silent ones still end at CONNECT_S, not 4 x 3 s."""
        tries = []

        class SilentSock:
            def __init__(self, *a, **kw):
                self.t = None

            def settimeout(self, t):
                self.t = t

            def connect(self, sa):
                tries.append((sa, self.t))
                time.sleep(self.t)
                raise socket.timeout("timed out")

            def close(self):
                pass
        four = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.%d" % i, 443)) for i in range(1, 5)]
        t0 = time.monotonic()
        with mock.patch.object(providers, "_resolve", return_value=four), mock.patch("socket.socket", SilentSock), \
                self.assertRaises(LpError) as cm:
            providers.pool_http("GET", "https://api.example.invalid/v1/gpu/prices")
        took = time.monotonic() - t0
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertFalse(cm.exception.sent)
        self.assertEqual(len(tries), 3)         # every try gets at least 1 s: the fourth has no time left
        self.assertLess(took, providers.CONNECT_S + 1.0)

    def test_slow_dns_gives_up_at_connect_deadline(self):
        real = socket.getaddrinfo

        def slow(*a, **kw):
            time.sleep(8)
            return real(*a, **kw)
        t0 = time.monotonic()
        with mock.patch("socket.getaddrinfo", slow), self.assertRaises(LpError) as cm:
            providers.pool_http("GET", "http://slow-dns.example.invalid/v1/gpu/prices")
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertLess(time.monotonic() - t0, providers.CONNECT_S + 1.0)

    def test_trickle_is_cut_at_the_total_read_deadline(self):
        """a server that sends one byte a second never trips a per-recv timeout; the total read deadline cuts it."""
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(4)
        stop = threading.Event()

        def serve():
            c, _ = s.accept()
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while not stop.is_set():
                try:
                    c.sendall(b" ")
                except OSError:
                    break
                time.sleep(0.5)
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        t0 = time.monotonic()
        try:
            with self.assertRaises(LpError) as cm:
                providers.pool_http("GET", "http://127.0.0.1:%d/v1/gpu/prices" % s.getsockname()[1], read_timeout=2.0,
                                    connect_timeout=1.0)
        finally:
            stop.set()
            s.close()
        took = time.monotonic() - t0
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertTrue(cm.exception.sent)
        self.assertGreater(took, 2.0)             # the trickle kept it going past the read share alone ...
        self.assertLess(took, 1.0 + 2.0 + 1.0)    # ... and the one total deadline (connect + read) cut it

    def test_cert_error_is_not_api_down(self):
        import ssl
        e = ssl.SSLCertVerificationError(1, "certificate verify failed")
        e.verify_message = "unable to get local issuer certificate"
        p, patch = _pool("https://127.0.0.1:9")
        with patch, mock.patch.object(providers, "_one_request", side_effect=e), self.assertRaises(LpError) as cm:
            p.offers("RTX4090")
        self.assertFalse(providers.is_api_down(cm.exception))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("certificate", str(cm.exception))
        self.assertIn("unable to get local issuer certificate", str(cm.exception))
        self.assertIsNot(providers._ANSWERS.get("ok"), False)

    def test_redirect_on_same_host_is_followed(self):
        seen = []

        class H(_H):
            def do_GET(self):
                seen.append(self.path)
                if self.path == "/v1/gpu/prices":
                    self.send_response(301)
                    self.send_header("Location", "/v1/gpu/prices/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = json.dumps({"models": []}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
        srv = _Srv(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        try:
            self.assertEqual(providers.pool_http("GET", base + "/v1/gpu/prices"), (200, {"models": []}))
            with self.assertRaises(LpError) as cm:
                providers.pool_http("POST", base + "/v1/gpu/launch", {})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(seen, ["/v1/gpu/prices", "/v1/gpu/prices/"])
        self.assertFalse(providers.is_api_down(cm.exception))
        self.assertNotEqual(cm.exception.code, 2)

    def test_rent_and_stop_alone_wait_long(self):
        seen = []
        p, patch = _pool("http://127.0.0.1:9")
        with patch, mock.patch.object(providers, "pool_http", side_effect=lambda m, u, b, h, read_timeout: seen.append(
                (m, u.rsplit("/v1/gpu", 1)[1], read_timeout)) or (200, {"state": "running"})):
            p.call("GET", "/prices")
            p.call("GET", "/launch/x1")
            p.call("POST", "/launch/x1/stop")
            p.call("POST", "/launch", {"gpu": "RTX4090"})
        self.assertEqual(seen, [("GET", "/prices", providers.READ_S), ("GET", "/launch/x1", providers.READ_S),
                                ("POST", "/launch/x1/stop", 120.0), ("POST", "/launch", 120.0)])

    def test_rent_sent_then_quiet_says_so(self):
        p, patch = _pool("http://127.0.0.1:9")
        with patch, mock.patch.object(providers, "pool_http", side_effect=providers.ApiDown(sent=True)), \
                self.assertRaises(LpError) as cm:
            p.call("POST", "/launch", {"gpu": "RTX4090"})
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertEqual(cm.exception.lpc, "api_unavailable")
        self.assertEqual(str(cm.exception), providers.RENT_LOST_TEXT)
        self.assertEqual(cm.exception.hint, "lpc gpu ls")


class TestPoolStop(unittest.TestCase):
    """the stop is slow on the server (bills, then destroys the box before it answers) and must survive a quiet poll"""

    def setUp(self):
        providers.reset()
        self.rec = {"id": "g-test1", "provider_id": "x1"}

    def tearDown(self):
        providers.reset()

    def _pool(self, answers):
        calls = []

        def call(m, path, body=None):
            calls.append((m, path))
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        return providers.PoolRental(call=call), calls

    def test_slow_stop_answer_is_waited_for(self):
        """a real local server that answers the stop after more than a GET's whole budget (QUICK_S): the stop succeeds."""
        class H(_H):
            def do_POST(self):
                time.sleep(providers.QUICK_S + 0.5)
                raw = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                raw = b'{"state": "destroyed"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        srv = _Srv(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        p, patch = _pool("http://127.0.0.1:%d" % srv.server_address[1])
        try:
            with patch:
                p.stop(self.rec)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_quiet_polls_are_retried(self):
        p, calls = self._pool([{"ok": True}, providers.ApiDown(), providers.ApiDown(), {"state": "destroyed"}])
        with mock.patch.object(providers, "STOP_POLL_S", 0):
            p.stop(self.rec)
        self.assertEqual(calls, [("POST", "/launch/x1/stop")] + [("GET", "/launch/x1")] * 3)

    def test_every_poll_quiet_says_it_may_bill(self):
        p, calls = self._pool([{"ok": True}] + [providers.ApiDown()] * providers.STOP_POLLS)
        with mock.patch.object(providers, "STOP_POLL_S", 0), self.assertRaises(LpError) as cm:
            p.stop(self.rec)
        e = cm.exception
        self.assertTrue(providers.is_api_down(e))
        self.assertEqual(e.lpc, "api_unavailable")
        self.assertIn("may still bill", str(e))
        self.assertIn("lpc gpu stop g-test1", str(e))
        self.assertNotIn("connect vast", str(e))
        self.assertEqual(e.hint, "lpc gpu stop g-test1")

    def test_stop_never_sent_says_it_may_bill_at_once(self):
        p, calls = self._pool([providers.ApiDown(sent=False)])
        with self.assertRaises(LpError) as cm:
            p.stop(self.rec)
        self.assertEqual(calls, [("POST", "/launch/x1/stop")])
        self.assertIn("may still bill", str(cm.exception))
        self.assertEqual(cm.exception.hint, "lpc gpu stop g-test1")

    def test_stop_sent_answer_lost_still_polls(self):
        p, calls = self._pool([providers.ApiDown(sent=True), {"state": "destroyed"}])
        p.stop(self.rec)
        self.assertEqual(calls, [("POST", "/launch/x1/stop"), ("GET", "/launch/x1")])

    def test_lpc_gpu_stop_exit_4_with_stop_hint(self):
        from lp.lpc import cmd_gpu, out
        from lp.gpurent import records
        down = providers.ApiDown(text=providers.STOP_DOWN_TEXT % ("g-test1", "g-test1"), hint="lpc gpu stop g-test1", sent=True)
        with mock.patch.object(records, "load", return_value=dict(self.rec)), \
                mock.patch.object(session, "stop", side_effect=down), self.assertRaises(out.Fail) as cm:
            cmd_gpu.run(["stop", "g-test1"])
        self.assertEqual(cm.exception.code, "api_unavailable")
        self.assertEqual(cm.exception.hint, "lpc gpu stop g-test1")

    def test_lpc_gpu_stop_all_goes_on_after_a_quiet_one(self):
        """--all: one quiet stop is a line on stderr (its own sentence, no doubled advice) and exit 1; the rest still stop."""
        import io
        from lp.gpurent import cli
        down = providers.ApiDown(text=providers.STOP_DOWN_TEXT % ("g-test1", "g-test1"), hint="lpc gpu stop g-test1", sent=True)
        other = {"id": "g-test2", "provider_id": "x2"}
        stopped = []

        def stop(r, reason=None, out=None, **kw):       # M17 adds bring_back=
            if r["id"] == "g-test1":
                raise down
            stopped.append(r["id"])
            return r
        with mock.patch.object(cli, "_rows", return_value=([dict(self.rec), other], [])), \
                mock.patch.object(session, "stop", side_effect=stop), mock.patch.object(cli, "_info", side_effect=lambda r: r["id"]), \
                mock.patch("lp.gpurent.records.cost", return_value=0.0), \
                mock.patch("sys.stderr", new=io.StringIO()) as err, mock.patch("sys.stdout", new=io.StringIO()):
            rc = cli.cmd_stop(["--all"])
        self.assertEqual(rc, 1)
        self.assertEqual(stopped, ["g-test2"])
        self.assertEqual(err.getvalue().count("may still bill"), 1, err.getvalue())

    def test_html_answer_is_api_down(self):
        s, url = _serve(200, b"<html>" + RAW.encode() + b"</html>")
        try:
            p, patch = _pool(url)
            with patch, self.assertRaises(LpError) as cm:
                p.offers("RTX4090")
        finally:
            s.shutdown()
            s.server_close()
        self.assertTrue(providers.is_api_down(cm.exception))
        self.assertTrue(_plain(str(cm.exception)))

    def test_4xx_says_its_own_sentence_only(self):
        s, url = _serve(400, {"error": "no such GPU\x1b[2J here", "trace": RAW})
        try:
            p, patch = _pool(url)
            with patch, self.assertRaises(LpError) as cm:
                p.offers("RTX4090")
        finally:
            s.shutdown()
            s.server_close()
        e = cm.exception
        self.assertFalse(providers.is_api_down(e))
        self.assertEqual(e.http, 400)
        self.assertEqual(str(e), "LogicPacks GPU: no such GPU here")

    def test_4xx_without_words(self):
        s, url = _serve(403, {"code": RAW})
        try:
            p, patch = _pool(url)
            with patch, self.assertRaises(LpError) as cm:
                p.offers("RTX4090")
        finally:
            s.shutdown()
            s.server_close()
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(str(cm.exception), "LogicPacks GPU: the LogicPacks API said no (HTTP 403)")

    def test_prices_still_work(self):
        s, url = _serve(200, {"models": [{"gpu": "RTX 4090", "available": True, "vram_gb": 24,
                                          "lowest_credits_h": 40}]})
        try:
            p, patch = _pool(url)
            with patch:
                try:
                    offers = p.offers("any")
                except LpError as e:
                    self.fail("a healthy answer raised: %s" % e)
        finally:
            s.shutdown()
            s.server_close()
        self.assertEqual([(o["gpu"], o["dph"], o["provider"]) for o in offers], [("RTX 4090", 0.4, "pool")])

    def test_down_marks_the_probe_cache(self):
        p, patch = _pool(_closed_url())
        with patch, self.assertRaises(LpError):
            p.offers("RTX4090")
        self.assertIs(providers._ANSWERS.get("ok"), False)


class _FakeProv:
    def __init__(self, name, ready=True, err=None, offers=(), last_kind=None):
        self.name, self.title = name, name.title()
        self._r, self._err, self._offers, self.last_kind = ready, err, list(offers), last_kind

    def ready(self):
        return (True, "") if self._r else (False, "not set up")

    def offers(self, gpu, disk_gb=30, limit=5):
        if self._err:
            raise self._err
        return list(self._offers)


def _down_pool():
    """the real pool provider whose API does not answer (what pool_http raises)"""
    def call(m, p, b=None):
        raise providers.ApiDown()
    return providers.PoolRental(call=call, signed_in=lambda: True, answers=lambda: True)


class TestFindOffers(unittest.TestCase):
    def setUp(self):
        providers.reset()

    def tearDown(self):
        providers.reset()

    def _set(self, **ps):
        for n in providers.ORDER:
            providers.set_provider(n, ps.get(n) or _FakeProv(n, ready=False))

    def test_pool_alone_down_is_api_unavailable(self):
        self._set(pool=_down_pool())
        with self.assertRaises(LpError) as cm:
            session.find_offers("RTX4090")
        self.assertEqual(cm.exception.lpc, "api_unavailable")
        self.assertIn(providers.GPU_DOWN, str(cm.exception))
        self.assertIn("nothing was rented", str(cm.exception))
        self.assertTrue(_plain(str(cm.exception)), str(cm.exception))

    def test_other_failure_keeps_error(self):
        self._set(pool=_down_pool(), vast=_FakeProv("vast", err=LpError("vast said no")))
        with self.assertRaises(LpError) as cm:
            session.find_offers("RTX4090")
        self.assertEqual(cm.exception.code, 1)
        self.assertIsNone(getattr(cm.exception, "lpc", None))

    def test_offline_machine_is_network(self):
        """signed in + a Vast key on a machine with no network: pool quiet, Vast unreachable -> network (not 1)."""
        from lp.machine.vastapi import VastError
        ve = VastError("vast POST /bundles/: <urlopen error [Errno 8] nodename nor servname provided>")
        ve.unreachable = "nodename nor servname provided"       # what lp/machine/vastapi.py sets when Vast does not answer
        self._set(pool=_down_pool(), vast=_FakeProv("vast", err=ve))
        with self.assertRaises(LpError) as cm:
            session.find_offers("RTX4090")
        self.assertEqual(cm.exception.code, 12)
        self.assertEqual(cm.exception.lpc, "network")

    def test_vast_offers_pool_down_is_a_note(self):
        o = providers.Offer(provider="vast", id="1", gpu="RTX 4090", dph=0.4)
        self._set(pool=_down_pool(), vast=_FakeProv("vast", offers=[o]))
        offers, errs = session.find_offers("RTX4090")
        self.assertEqual(offers, [o])
        self.assertEqual(errs, ["LogicPacks credits did not answer (%s)" % providers.GPU_DOWN])

    def test_warm_signed_in_api_down_is_api_unavailable(self):
        """OFF-15: nothing ready, and the pool says the API is the reason (signed in): exit 4, not 9."""
        self._set(pool=_FakeProv("pool", ready=False, last_kind="api_unavailable"))
        with self.assertRaises(LpError) as cm:
            session.find_offers("any")
        self.assertEqual(cm.exception.lpc, "api_unavailable")
        self.assertIn(providers.GPU_DOWN, str(cm.exception))
        with self.assertRaises(LpError) as cm:
            session.find_offers("any", provider="pool")
        self.assertEqual(cm.exception.lpc, "api_unavailable")

    def test_signed_out_stays_missing_dependency(self):
        self._set(pool=_FakeProv("pool", ready=False, last_kind="not_signed_in"))
        with self.assertRaises(LpError) as cm:
            session.find_offers("any")
        self.assertEqual(cm.exception.code, 5)
        self.assertIn("lpc connect vast", str(cm.exception))


class TestExitMapping(unittest.TestCase):
    def test_cmd_gpu_maps_api_unavailable_to_4(self):
        from lp.lpc import cmd_gpu, out
        self.assertEqual(cmd_gpu._MAP[14], "api_unavailable")
        self.assertEqual(out.CODE["api_unavailable"], 4)
        self.assertIn("api_unavailable", cmd_gpu.SPEC["exits"])
        with mock.patch("lp.gpurent.cli.dispatch", side_effect=providers.ApiDown(503)), \
                self.assertRaises(out.Fail) as cm:
            cmd_gpu.run(["prices"])
        self.assertEqual(cm.exception.code, "api_unavailable")
        self.assertIn("lpc connect vast", cm.exception.hint)      # 1.1.1's usual hint when no better next step is known


if __name__ == "__main__":
    unittest.main()
